import base64
import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from alert_ledger import Ledger, market_key, known_claims


class FakeLedger(Ledger):
    def __init__(self):
        self.file = None
        self.revision = 0
        self.conflict = True

    def ensure_branch(self):
        pass

    def request(self, method, path, body=None):
        if method == "GET":
            return (200, self.file) if self.file else (404, None)
        if self.conflict:
            self.conflict = False
            return 409, None
        if self.file and body.get("sha") != self.file["sha"]:
            return 409, None
        self.revision += 1
        self.file = {"content": body["content"], "sha": str(self.revision)}
        return 200, None


class LedgerTests(unittest.TestCase):
    @patch("alert_ledger.known_claims", return_value={})
    def test_claims_across_books_and_release(self, _):
        ledger = FakeLedger()
        game = {"game_id": 123, "tipoff": (datetime.now(UTC) + timedelta(hours=4)).isoformat()}
        result = {"line": 161.5, "side": "OVER"}
        first = ledger.claim(game, result)
        self.assertIsNotNone(first)
        self.assertIsNone(ledger.claim(game, result | {"book": "Other", "price": -110}))
        self.assertIsNotNone(ledger.claim(game, result | {"line": 162.5}))
        self.assertIsNotNone(ledger.claim(game, result | {"side": "UNDER"}))
        self.assertTrue(ledger.release(first))
        self.assertIsNotNone(ledger.claim(game, result))

    def test_both_spread_paths_share_one_game_claim(self):
        ledger = FakeLedger()
        game = {"game_id": 444, "tipoff": (datetime.now(UTC)+timedelta(hours=2)).isoformat()}
        spread = {"market":"spread","line":-1.5,"category":"spread"}
        self.assertIsNotNone(ledger.claim_opening(game,spread))
        self.assertIsNone(ledger.claim_opening(game,spread | {"line":3,"category":"underdog_spread"}))
        self.assertIsNotNone(ledger.claim_opening(game,{"market":"total","line":147.5}))

    def test_previous_version_claim_stops_second_total(self):
        ledger = FakeLedger()
        game = {"game_id": 555, "tipoff": (datetime.now(UTC)+timedelta(hours=2)).isoformat()}
        self.assertIsNotNone(ledger.claim(game,{"line":151.5,"side":"UNDER"}))
        self.assertIsNone(ledger.claim_opening(game,{"market":"total","line":150.5},[151.5]))

    def test_known_play_key(self):
        self.assertIn(market_key("401920813", "161.50", "over"), known_claims())


if __name__ == "__main__":
    unittest.main()

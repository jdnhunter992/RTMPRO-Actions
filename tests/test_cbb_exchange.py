import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cbb_exchange import monitor, cap, cost
from cbb_poll import build_panel, attach
from cbb_opening_evaluation import evaluate, POLICY, verify_receipt
from publish_propline_game_odds import selected_book_markets, _market_period_is_full_game


class ExchangeTest(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.now = datetime(2026, 12, 1, tzinfo=UTC)
        self.t = self.now.isoformat()
        tip = (self.now + timedelta(hours=3)).isoformat()
        self.g = dict(game_id=1, tipoff=tip, home="A", away="B", home_id=1, away_id=2,
                      home_spread=2, away_spread=-2, home_score=70, away_score=72, total=142)
        self.a = dict(game_id=1, team="A", rule="F_AND", market="spread", book="fliff",
                      line=4, price=-110, at=self.t, paper_only=True, orders=False, category="spread")
        self.item = dict(game=self.g, alert=self.a, provider_tip=tip)
        self.ledger = Mock()
        self.send = Mock(return_value=True)
        self.event = dict(id="x", home_team="B", away_team="A", commence_time=tip,
                          bookmakers=[dict(key=b, markets=[], last_update=self.t)
                                      for b in ("novig", "kalshi")])
        self.data = dict(poll=dict(observed_at=self.t, events=[self.event]), exchange=[])
        self.alias = {"A": 1, "B": 2}

    def poll(self, *items):
        return monitor(self.root, self.data, items, {"1": self.g}, self.alias,
                       self.ledger, self.send, clock=lambda: self.now)

    def test_price(self):
        self.assertAlmostEqual(cap(-110), cost(-115))
        self.assertAlmostEqual(cap(102), cost(-103))
        self.assertAlmostEqual(cap(105), .5)

    def test_ladder_receipt_and_reversed_fixture(self):
        self.event["bookmakers"][0]["markets"] = [dict(key="spreads", last_update=self.t,
            outcomes=[dict(name=n, point=l, price=-105) for n,l in
                      [("A", 4), ("B", -4), ("A", 3), ("B", -3)]] +
                     [dict(name="A", point=5, price=-101, suspended=True)])]
        panel = build_panel([self.event], dict(observed_at=self.t, captured_at=self.t, complete=True),
                            1, selected_book_markets, _market_period_is_full_game)
        state = dict(schema_version=1, markets={})
        attach(state, panel, self.now)
        self.data = verify_receipt(state, state["cbb_receipt"]["id"])
        self.assertEqual(len(self.data["exchange"]), 4)
        self.assertTrue(self.data["poll"]["events"][0]["bookmakers"][0]["markets"][0]["suspended"])
        self.assertEqual(self.poll(self.item)["sent"], 1)
        self.assertIn("Novig | A +4", self.send.call_args.args[1])

    def test_quiet_poll_and_first_qualifying_price(self):
        self.data["exchange"] = [["x", "novig", "away", 2, -101, self.t],
                                 ["x", "kalshi", "away", 3, -110, self.t]]
        self.assertEqual(self.poll(self.item)["watching"], 1)
        self.now += timedelta(minutes=10)
        t = self.now.isoformat()
        self.data["poll"]["observed_at"] = t
        self.data["exchange"] = [["x", "novig", "away", 2.5, -110, t],
                                 ["x", "kalshi", "away", 3, -102, t]]
        self.assertEqual(self.poll()["kalshi_sent"], 1)
        self.assertEqual(self.poll()["sent"], 0)
        self.ledger.claim_opening.return_value = None
        self.assertEqual(self.poll(self.item)["duplicate"], 1)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("monitoring started", self.send.call_args_list[0].args[0])
        self.assertIn("quote matched", self.send.call_args_list[1].args[0])

    def test_dog_and_age(self):
        self.a.update(rule="dog", line=1.5, category="underdog_spread")
        row = ["x", "novig", "away", 0, -110, self.t]
        self.data["exchange"] = [row]
        self.assertEqual(self.poll(self.item)["sent"], 0)
        row[3] = .5
        row[5] = (self.now - timedelta(seconds=301)).isoformat()
        self.assertEqual(self.poll()["sent"], 0)
        row[5] = self.t
        self.assertEqual(self.poll()["novig_sent"], 1)

    def test_expiry_and_rejection(self):
        self.data["exchange"] = [["x", "novig", "away", 2.5, -110, self.t]]
        self.item["start_notified"] = True
        self.send.return_value = False
        self.assertEqual(self.poll(self.item)["delivery_error"], 1)
        self.ledger.release.assert_called_once()
        self.now += timedelta(minutes=166)
        self.assertEqual(self.poll()["expired"], 1)

    def test_timeout_keeps_claim_and_definite_rejection_retries(self):
        self.data["exchange"] = [["x", "novig", "away", 4, -105, self.t]]
        self.item["start_notified"] = True
        self.send.side_effect = [TimeoutError(), False, True]
        self.assertEqual(self.poll(self.item)["delivery_unknown"], 1)
        self.ledger.release.assert_not_called()
        self.assertEqual(self.poll(self.item)["delivery_error"], 1)
        self.ledger.release.assert_called_once()
        self.assertEqual(self.poll()["sent"], 1)
        body = self.send.call_args.args[1]
        self.assertIn("A +4 (-105)", body)
        self.assertIn("No order placed", body)

    def test_start_and_match_same_poll(self):
        self.data["exchange"] = [["x", "novig", "away", 4, -105, self.t]]
        counts = self.poll(self.item)
        self.assertEqual((counts["start_sent"], counts["sent"]), (1, 1))
        first, second = self.send.call_args_list
        self.assertIn("monitoring started", first.args[0])
        self.assertIn("-115", first.args[1])
        self.assertIn("quote matched", second.args[0])
        self.assertIn("No order placed", second.args[1])

    def test_total_disabled(self):
        model = Mock()
        model.totals.board = {"games":{"1":self.g}}
        model.project.return_value = self.g
        model.sides.return_value = dict(version=POLICY, alerts=[], reasons={}, registered_books=2)
        row = dict(event_id="x", alert_id="q", sport="ncaab", period="full_game",
                   market="total", status="new", first_observed_at=self.t, home_team="B",
                   away_team="A", start_time=self.g["tipoff"], bookmaker="fliff",
                   bookmaker_title="Fliff", quote={})
        self.data["new_ids"] = ["q"]
        audit = []
        queue, counts = evaluate(model, dict(markets={"q":row}, updated_at=self.t),
                                 self.data, self.alias, {}, audit=audit)
        self.assertEqual((queue, counts["totals_disabled"]), ([], 1))
        self.assertIn("disabled", audit[0]["reason"])
        model.total.assert_not_called()
        model.sides.assert_called_once()

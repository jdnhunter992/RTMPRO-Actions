import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from scripts import notify_opening_markets as n

NOW = datetime(2026, 12, 16, 18, tzinfo=timezone.utc)
START = (NOW + timedelta(hours=6)).isoformat()
SCOPE = {"ncaab"}


def feed(*games):
    return {"schema_version": 2, "generated_at": NOW.isoformat(), "games": list(games)}


def book(key="pinnacle", **fields):
    return {"key": key, "title": key, **fields}


def game(*books, eid="g1", sport="ncaab", start=START):
    return {"event_id": eid, "sport": sport, "awayTeam": "Away", "homeTeam": "Home",
            "gameTime": start, "books": list(books)}


ML = dict(awayML=-105, homeML=-115)
SP = dict(awaySpread=2.5, homeSpread=-2.5, awaySpreadOdds=-110, homeSpreadOdds=-110)
TOT = dict(over=145.5, under=145.5, overOdds=-110, underOdds=-110)


class OpeningMarketsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state.json"

    def tearDown(self):
        self.temp.cleanup()

    def detect(self, current, prior=None, state=None, now=NOW, sports=SCOPE):
        return n.detect(current, prior, self.root, state, sports, now)

    @staticmethod
    def pending(state):
        return [r for r in state["markets"].values() if r["status"] == "pending"]

    def test_initial_baseline_does_not_alert_existing_and_detects_new_book_market(self):
        prior = feed(game(book(**ML)))
        current = feed(game(book(**ML, **SP), book("fd", **ML)))
        state = self.detect(current, prior)
        self.assertEqual({(r["bookmaker"], r["market"]) for r in self.pending(state)},
                         {("pinnacle", "spread"), ("fd", "moneyline")})

    def test_first_run_without_prior_suppresses_flood(self):
        state = self.detect(feed(game(book(**ML, **SP, **TOT))))
        self.assertEqual(len(state["markets"]), 3)
        self.assertEqual(self.pending(state), [])

    def test_price_and_point_movement_and_reappearance_do_not_alert_twice(self):
        state = self.detect(feed(game(book(**ML, **SP))), feed())
        for r in self.pending(state):
            r["status"] = "delivered"
        old_quote = copy.deepcopy(state["markets"])
        changed = feed(game(book(awayML=-120, homeML=110, awaySpread=3, homeSpread=-3,
                                 awaySpreadOdds=-110, homeSpreadOdds=-110)))
        state = self.detect(changed, state=state, now=NOW + timedelta(minutes=10))
        state = self.detect(feed(), state=state, now=NOW + timedelta(minutes=20))
        state = self.detect(changed, state=state, now=NOW + timedelta(minutes=30))
        self.assertFalse(self.pending(state))
        self.assertEqual({k: v["quote"] for k, v in state["markets"].items()},
                         {k: v["quote"] for k, v in old_quote.items()})

    def test_new_event_and_new_market_trigger(self):
        state = self.detect(feed(game(book(**ML))), feed())
        state = self.detect(feed(game(book(**ML, **SP)), game(book(**TOT), eid="g2")), state=state)
        self.assertEqual(len(self.pending(state)), 3)

    def test_only_complete_valid_two_sided_upcoming_markets_in_scope(self):
        bad = book(awayML=-110, homeML=0, awaySpread=2, homeSpread=2,
                   awaySpreadOdds=-110, homeSpreadOdds=-110, over=140, under=141, overOdds=-110, underOdds=-110)
        payload = feed(game(bad), game(book(**TOT), eid="nba", sport="nba"),
                       game(book(**TOT), eid="live", start=NOW.isoformat()),
                       game(book(**TOT), eid="good"))
        self.assertEqual([r["event_id"] for r in self.pending(self.detect(payload, feed()))], ["good"])

    def test_seed_temporarily_missing_historical_market(self):
        history = self.root / "ncaab/events/g1.json"
        history.parent.mkdir(parents=True)
        history.write_text(json.dumps({"event_id": "g1", "commence_time": START,
            "history": [{"bookmaker":"pinnacle","market":"h2h","side":s,"price":-110} for s in ("away","home")]}))
        state = self.detect(feed(game(book(**ML))), feed())
        self.assertFalse(self.pending(state))

    def test_disabled_webhook_preserves_pending_and_retry_then_ack(self):
        state = self.detect(feed(game(book(**ML))), feed())
        n.write_json(self.state, state)
        calls = []
        def failure(*args):
            raise TimeoutError("secret must not leak")
        self.assertEqual(n.deliver(self.state, "", NOW), 0)
        self.assertEqual(n.deliver(self.state, "configured", NOW, failure), 0)
        self.assertEqual(len(self.pending(n.read_json(self.state))), 1)
        self.assertEqual(n.deliver(self.state, "configured", NOW, lambda w,m: calls.append(m)), 1)
        self.assertEqual(n.deliver(self.state, "configured", NOW, lambda w,m: calls.append(m)), 0)
        self.assertEqual(len(calls), 1)
        payload = json.loads(calls[0].split("\n", 1)[1])
        self.assertEqual(payload["markets"][0]["quote"]["away"]["price"], -105)
        self.assertEqual(payload["markets"][0]["alert_id"], next(iter(state["markets"])))

    def test_expiration_and_retention(self):
        state = self.detect(feed(game(book(**ML))), feed())
        at_start = NOW + timedelta(hours=6)
        state = self.detect(feed(), state=state, now=at_start)
        self.assertEqual(next(iter(state["markets"].values()))["status"], "expired")
        state = self.detect(feed(), state=state, now=at_start + timedelta(hours=24))
        self.assertFalse(state["markets"])

    def test_newly_enrolled_sport_baselines_existing(self):
        state = self.detect(feed(game(book(**ML))), feed())
        with_nba = feed(game(book(**ML)), game(book(**SP), sport="nba", eid="nba"))
        state = self.detect(with_nba, with_nba, state, sports={"nba", "ncaab"})
        self.assertEqual({r["sport"] for r in self.pending(state)}, {"ncaab"})

    def test_batch_limits_and_stable_ids(self):
        state = self.detect(feed(*(game(book(**ML, **SP, **TOT), eid=f"g{i}") for i in range(40))), feed())
        n.write_json(self.state, state)
        rows = self.pending(state)
        self.assertEqual({r["alert_id"] for r in rows}, {r["alert_id"] for b in n.batches(rows) for r in b})
        self.assertTrue(all(len(n.alert_payload(b)) <= n.MAX_MESSAGE_CHARS for b in n.batches(rows)))
        with patch.object(n, "MAX_MESSAGE_CHARS", 1400), patch.object(n, "MAX_BATCHES_PER_RUN", 2):
            calls = []
            count = n.deliver(self.state, "configured", NOW, lambda w,m: calls.append(m))
            self.assertEqual(len(calls), 2)
            self.assertGreater(count, 0)
            self.assertGreater(len(self.pending(n.read_json(self.state))), 0)

    def test_realistic_opening_market_burst_is_not_split_by_slack(self):
        games = [game(book(**ML, **SP, **TOT), eid=f"event-{i}") for i in range(10)]
        for g in games:
            g["awayTeam"] = "Long College Basketball Away Team Name"
            g["homeTeam"] = "Long College Basketball Home Team Name"
        state = self.detect(feed(*games), feed())
        n.write_json(self.state, state)
        calls = []
        with patch.object(n.time, "sleep") as sleep:
            self.assertEqual(n.deliver(self.state, "configured", NOW, lambda w,m: calls.append(m)), 30)
        self.assertGreater(len(calls), 1)
        self.assertEqual(sleep.call_count, len(calls) - 1)
        self.assertTrue(all(len(m) <= 3500 for m in calls))
        received = []
        for m in calls:
            prefix, payload = m.split("\n", 1)
            self.assertEqual(prefix, "RTMPRO_OPENING_MARKETS_V1")
            received.extend(json.loads(payload)["markets"])
        self.assertCountEqual([r["alert_id"] for r in received], list(state["markets"]))

    def test_corrupt_state_not_reset(self):
        with self.assertRaises(ValueError):
            self.detect(feed(), state={"schema_version": 999})

    def test_snapshot_fold_uses_no_provider_fetches(self):
        # The input is the real publisher's normalized game-card schema.
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected fetch")):
            self.assertEqual(len(self.pending(self.detect(feed(game(book(**ML))), feed()))), 1)


if __name__ == "__main__":
    unittest.main()

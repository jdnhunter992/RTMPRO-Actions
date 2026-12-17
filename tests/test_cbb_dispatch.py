import copy
import io
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import notify_opening_markets as notify
import publish_propline_game_odds as publisher
from cbb_opening_evaluation import (
    new_markets,
    side_openings,
    total_quote,
    verify_receipt,
)
from cbb_poll import attach, build_panel, incomplete
from dispatch_cbb_poll import dispatch
from evaluate_cbb_openings import deliver, pushover, validate_pushover

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
TIP = (NOW + timedelta(hours=8)).isoformat()


def event():
    def market(key, names, prices, points):
        return dict(
            key=key,
            last_update=(NOW - timedelta(seconds=6)).isoformat(),
            outcomes=[
                dict(name=name, price=price, point=point)
                for name, price, point in zip(names, prices, points)
            ],
        )

    sides = ["Home", "Away"]
    return dict(
        id="e1",
        home_team="Home",
        away_team="Away",
        commence_time=TIP,
        bookmakers=[
            dict(
                key="draftkings",
                last_update=(NOW - timedelta(seconds=3)).isoformat(),
                markets=[
                    market("spreads", sides, [-111, -109], [-2.5, 2.5]),
                    market("h2h", sides, [-155, 130], [None, None]),
                    market("totals", ["Over", "Under"], [-108, -112], [144.5, 144.5]),
                ],
            )
        ],
    )


def panel(e):
    return build_panel(
        [e],
        dict(
            complete=True,
            observed_at=NOW.isoformat(),
            captured_at=(NOW - timedelta(seconds=1)).isoformat(),
        ),
        41,
        publisher.selected_book_markets,
        publisher._market_period_is_full_game,
    )


def state_for(e):
    feed = dict(
        schema_version=2,
        generated_at=NOW.isoformat(),
        games=[publisher.build_game_card_odds("ncaab", e, NOW.isoformat())],
    )
    state = {
        "schema_version": 1,
        "cbb_model_initialized_at": "baseline",
        "initialized_sports": ["ncaab"],
        "markets": {},
    }
    state = notify.detect(feed, None, None, state, {"ncaab"}, NOW)
    attach(state, panel(e), NOW)
    return state


class CbbDispatchTests(unittest.TestCase):
    def test_every_book_including_exchanges_and_unknown_keys(self):
        e = event()
        b = e["bookmakers"][0]
        keys = [
            "novig",
            "courtside",
            "kalshi",
            "pinnacle",
            "new_book_in_propline",
            "bet99",
            "veikkaus",
            "smarkets",
            "draftkings",
            "betmgm",
        ]
        e["bookmakers"] = [dict(copy.deepcopy(b), key=key) for key in keys]
        state = state_for(e)
        data = state["cbb_receipt"]["data"]
        new = new_markets(data, state, {"e1": 1}, {})
        self.assertEqual(len(new), len(keys) * 3)
        self.assertEqual(
            {b["key"] for b in data["poll"]["events"][0]["bookmakers"]}, set(keys)
        )
        self.assertEqual(len(side_openings(data["poll"], new)[1]), 2 * len(keys))

    def test_empty_shell_and_real_suspension(self):
        e = event()
        book = e["bookmakers"][0]
        for market in book["markets"]:
            market["outcomes"] = []
        book["markets"][1]["suspended"] = True
        listing = panel(e)["poll"]["events"][0]["bookmakers"][0]["markets"]
        self.assertEqual([m["key"] for m in listing], ["h2h"])
        self.assertTrue(listing[0]["suspended"])

    @patch.dict(
        os.environ, {"PUSHOVER_APP_TOKEN": "app", "PUSHOVER_USER_KEY": "recipient"}
    )
    @patch("evaluate_cbb_openings.urlopen")
    def test_real_request_construction_without_network(self, http):
        http.side_effect = [
            io.BytesIO(b'{"status":1,"devices":["test"]}'),
            io.BytesIO(b'{"status":1}'),
        ]
        self.assertTrue(validate_pushover())
        self.assertTrue(pushover("Home vs Away", "Under 151.5 (-108) Novig"))
        validation, send = [call.args[0] for call in http.call_args_list]
        self.assertEqual(
            validation.full_url, "https://api.pushover.net/1/users/validate.json"
        )
        self.assertNotIn("message", parse_qs(validation.data.decode()))
        self.assertEqual(send.full_url, "https://api.pushover.net/1/messages.json")
        self.assertEqual(send.method, "POST")
        self.assertEqual(
            parse_qs(send.data.decode())["message"], ["Under 151.5 (-108) Novig"]
        )

    def test_three_markets_one_dispatch(self):
        state = state_for(event())
        env = state["cbb_receipt"]
        calls = []
        dispatch(state, "test/repo", "test", 41, send=calls.append, publisher_run="777")
        self.assertEqual(calls, [{"receipt_id": env["id"], "publisher_run": "777"}])
        data = verify_receipt(state, env["id"])
        index = new_markets(data, state, {"e1": 1}, {})
        self.assertEqual({k[2] for k in index}, {"moneyline", "spread", "total"})
        self.assertEqual(len(side_openings(data["poll"], index)[1]), 2)
        row = index["e1", "draftkings", "total"]
        game = dict(game_id=1, home_id=2, away_id=3, neutral=False, tipoff=TIP)
        q = total_quote(row, game, data["poll"]["observed_at"])
        self.assertEqual(
            (q["total"], q["over_price"], q["under_price"]), (144.5, -108, -112)
        )
        self.assertEqual(q["observed_at"], NOW.isoformat())

    def test_first_enrollment_suppresses_backlog_but_dispatches_panel(self):
        e = event()
        state = state_for(e)
        del state["cbb_model_initialized_at"]
        self.assertEqual(attach(state, panel(e), NOW), 0)
        self.assertFalse(state["cbb_receipt"]["data"]["new_ids"])
        self.assertEqual(
            side_openings(state["cbb_receipt"]["data"]["poll"], {})[1], set()
        )
        calls = []
        dispatch(state, "test/repo", "test", 41, send=calls.append, publisher_run="777")
        self.assertEqual(len(calls), 1)

    def test_quiet_poll_and_real_clocks(self):
        e = event()
        b = e["bookmakers"][0]
        b["markets"] = []
        p = panel(e)["poll"]
        item = p["events"][0]["bookmakers"][0]
        self.assertEqual(item["markets"], [])
        self.assertEqual(item["last_update"], b["last_update"])
        self.assertNotEqual(p["observed_at"], p["captured_at"])

    def test_missing_clocks_and_suspension_do_not_create_false_absence(self):
        e = event()
        b = e["bookmakers"][0]
        b["markets"][0]["outcomes"][0]["suspended"] = True
        del b["markets"][1]["last_update"]
        b["markets"][2]["closed"] = True
        data = panel(e)
        offers = {
            m["key"]: m for m in data["poll"]["events"][0]["bookmakers"][0]["markets"]
        }
        self.assertTrue(offers["spreads"]["suspended"])
        self.assertIsNone(offers["h2h"]["last_update"])
        self.assertFalse(data["totals"])

    def test_change_of_receipt_sequence_or_price_fails(self):
        state = state_for(event())
        with self.assertRaises(ValueError):
            dispatch(state, "test/repo", "test", 42, publisher_run="777", send=Mock())
        dispatch(state, "test/repo", "test", 41, publisher_run="777", send=Mock())
        verify_receipt(state, state["cbb_receipt"]["id"])
        changed = copy.deepcopy(state)
        changed["cbb_receipt"]["data"]["totals"][0][2][0]["price"] = -105
        with self.assertRaises(ValueError):
            verify_receipt(changed, state["cbb_receipt"]["id"])
        changed = copy.deepcopy(state)
        aid = changed["cbb_receipt"]["data"]["new_ids"][0]
        changed["markets"][aid]["quote"] = {}
        with self.assertRaises(ValueError):
            verify_receipt(changed, state["cbb_receipt"]["id"])
        data = state["cbb_receipt"]["data"]
        market = data["poll"]["events"][0]["bookmakers"][0]["markets"][0]
        market["outcomes"][0]["price"] = -199
        snapshot, _ = side_openings(
            data["poll"], new_markets(data, state, {"e1": 1}, {})
        )
        outcomes = snapshot["events"][0]["bookmakers"][0]["markets"][0]["outcomes"]
        self.assertEqual([item["price"] for item in outcomes], [-155, 130])
        self.assertEqual(market["outcomes"][0]["price"], -199)

    def test_partial_response_fails(self):
        self.assertTrue(incomplete({"meta": {"total": 2}}, 1))
        self.assertTrue(incomplete({"pagination": {"has_more": True}}, 1))
        self.assertTrue(incomplete({"complete": False}, 1))

    def test_failed_notification_and_retry(self):
        alert = dict(
            category="underdog_spread",
            market="spread",
            book="fanduel",
            team="Home",
            side="HOME",
            price=-107,
            line=4.5,
            at=(NOW - timedelta(days=3)).isoformat(),
        )
        game = dict(
            home="Home",
            away="Away",
            home_score=71,
            away_score=75,
            home_spread=4,
            tipoff=TIP,
        )
        q = [
            dict(
                alert=alert,
                game=game,
                title="FanDuel",
                legacy_lines=[],
                provider_tip=TIP,
            )
        ]
        ledger = Mock()
        send = Mock(return_value=True)
        self.assertEqual(deliver(q, ledger, send)["sent"], 1)
        body = send.call_args.args[1]
        self.assertIn("Home +4.5 (-107) FanDuel", body)
        self.assertNotIn("moneyline", body.lower())
        deliver(q, ledger, Mock(side_effect=TimeoutError))
        ledger.release.assert_not_called()
        deliver(q, ledger, Mock(return_value=False))
        ledger.release.assert_called_once()
        self.assertEqual(
            deliver(q, ledger, send)["sent"],
            1,
        )
        self.assertEqual(send.call_count, 2)


if __name__ == "__main__":
    unittest.main()

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts.publish_sharp_tracker import (
    SPORTS, build_payloads, make_event, match_source_event, read_json, retry_delay,
    validate_dataset, write_output,
)


NOW = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
STAMP = "2026-11-30T18:00:00Z"


def app_event(sport="nfl", event_id="rtm-1", away="Buffalo Bills", home="New York Jets",
              start="2026-12-01T01:15:00Z", **extra):
    return {"sport": sport, "event_id": event_id, "away_team": away, "home_team": home,
            "away_abbr": "BUF", "home_abbr": "NYJ", "commence_time": start,
            "status": "scheduled", **extra}


def selection(sharp=65, mush=30, **extra):
    return {"sharp_pct": sharp, "mush_pct": mush, "differential": 34.9,
            "public_bet_pct": 50, "money_pct": 55, "money_risked": 0, **extra}


def source_event(sport="nfl", event_id="src-1", away="Buffalo Bills", home="New York Jets",
                 start="2026-12-01T01:15:00Z", **extra):
    markets = {
        "moneyline": {"status": "available", "home": selection(40, 70, public_bet_pct=48, money_pct=45),
                       "away": selection(60, 30, public_bet_pct=52, money_pct=55),
                       "source_differential": 34.9, "favored_selection": "away", "sharp_bet_count": 0,
                       "mush_bet_count": 4, "ranked_bet_count": 10, "total_bet_count": 20,
                       "total_money_risked": 0, "fetched_at": STAMP, "source_url": "https://example.test"},
        "spread": {"status": "insufficient_data", "home_line": -2.5, "away_line": 2.5},
        "total": {"status": "not_available", "line": None},
    }
    return {"sport": sport, "event_id": event_id, "home_team": home, "away_team": away,
            "commence_time": start, "markets": markets, **extra}


class SharpTrackerPublisherTests(unittest.TestCase):
    def test_all_seven_app_sports_map_to_the_documented_leagues(self):
        self.assertEqual(SPORTS, {"nfl": "nfl", "cfb": "ncaaf", "ncaab": "ncaab",
                                  "nhl": "nhl", "mlb": "mlb", "wnba": "wnba", "nba": "nba"})
        events = [app_event(sport=sport, event_id=f"id-{sport}") for sport in SPORTS]
        sources = [source_event(sport=sport, event_id=f"src-{sport}") for sport in SPORTS]
        payloads, issues = build_payloads(events, sources, NOW, False, set(SPORTS))
        self.assertEqual(set(payloads), set(SPORTS))
        self.assertTrue(all(payload["events"][0]["league"] == SPORTS[sport] for sport, payload in payloads.items()))
        self.assertEqual(issues, [])
        for payload in payloads.values():
            event = payload["events"][0]
            self.assertEqual(event["markets"]["moneyline"]["status"], "available")
            self.assertEqual(event["markets"]["spread"]["status"], "insufficient_data")
            self.assertEqual(event["markets"]["total"]["status"], "not_available")

    def test_live_disabled_state_is_explicitly_access_restricted(self):
        payloads, _ = build_payloads([app_event()], [], NOW, False, {"nfl"}, source_disabled=True)
        self.assertEqual(payloads["nfl"]["events"][0]["markets"]["moneyline"]["status"], "access_restricted")

    def test_market_values_preserve_source_differential_and_zero(self):
        src = source_event()
        src["markets"]["moneyline"]["home"] = selection(0, 100, differential=-99.7)
        event = make_event(app_event(), src, False, "team_time", STAMP)
        market = event["markets"]["moneyline"]
        self.assertEqual(market["home"]["sharp_pct"], 0)
        self.assertEqual(market["home"]["differential"], -99.7)
        self.assertEqual(market["home"]["selection_differential"], -100)
        self.assertEqual(market["away"]["money_risked"], 0)
        self.assertIsNone(event["markets"]["total"]["over"])

    def test_published_differential_keeps_source_precision_over_rounded_sides(self):
        event = make_event(app_event(), source_event(), False, "team_time", STAMP)
        away = event["markets"]["moneyline"]["away"]
        self.assertEqual(away["differential"], 34.9)
        self.assertEqual(away["selection_differential"], 30)

    def test_aliases_and_reversed_home_away_are_matched_and_remapped(self):
        app = app_event(away="Buffalo", home="New York", away_aliases=["BUF", "Buffalo Bills"],
                        home_aliases=["NYJ", "New York Jets"])
        source = source_event(away="New York Jets", home="Buffalo Bills")
        matched, reversed_teams, method = match_source_event(app, [source])
        self.assertIs(matched, source)
        self.assertTrue(reversed_teams)
        self.assertEqual(method, "team_time")
        event = make_event(app, source, reversed_teams, method, STAMP)
        self.assertEqual(event["markets"]["moneyline"]["home"]["sharp_pct"], 60)
        self.assertEqual(event["markets"]["moneyline"]["favored_selection"], "home")
        self.assertEqual(event["markets"]["spread"]["home_line"], 2.5)

    def test_publisher_uses_college_team_crosswalk_and_publishes_side_aliases(self):
        app = app_event("cfb", "cfb-1", away="Louisiana Tech", home="Georgia Southern",
                        away_abbr="LT", home_abbr="GASO")
        source = source_event("cfb", "src-cfb-1", away="Georgia Southern Eagles",
                              home="Louisiana Tech Bulldogs")
        matched, reversed_teams, method = match_source_event(app, [source])
        self.assertIs(matched, source)
        self.assertTrue(reversed_teams)
        self.assertEqual(method, "team_time")
        event = make_event(app, source, reversed_teams, method, STAMP)
        self.assertIn("Georgia Southern Eagles", event["home_aliases"])
        self.assertIn("Louisiana Tech Bulldogs", event["away_aliases"])

    def test_provider_event_id_resolves_mlb_doubleheader_and_neutral_site(self):
        app1 = app_event("mlb", "rtm-g1", "New York Yankees", "Boston Red Sox",
                         "2026-07-04T17:00:00Z", source_event_id="mlb-1", neutral_site=True)
        app2 = app_event("mlb", "rtm-g2", "New York Yankees", "Boston Red Sox",
                         "2026-07-04T22:00:00Z", source_event_id="mlb-2")
        sources = [source_event("mlb", "mlb-1", "New York Yankees", "Boston Red Sox", "2026-07-04T17:00:00Z"),
                   source_event("mlb", "mlb-2", "New York Yankees", "Boston Red Sox", "2026-07-04T22:00:00Z")]
        self.assertEqual(match_source_event(app1, sources)[2], "provider_id")
        self.assertEqual(match_source_event(app2, sources)[0]["event_id"], "mlb-2")
        no_id_doubleheader = app_event("mlb", "rtm-g1-no-id", "New York Yankees", "Boston Red Sox",
                                       "2026-07-04T17:05:00Z")
        self.assertEqual(match_source_event(no_id_doubleheader, sources)[0]["event_id"], "mlb-1")
        self.assertTrue(app1["neutral_site"])

    def test_ambiguous_doubleheader_without_time_or_id_is_not_fuzzy_matched(self):
        app = app_event("mlb", "rtm", "Mets", "Phillies", start=None)
        sources = [source_event("mlb", "a", "Mets", "Phillies", "2026-07-04T17:00:00Z"),
                   source_event("mlb", "b", "Mets", "Phillies", "2026-07-04T22:00:00Z")]
        self.assertEqual(match_source_event(app, sources), (None, False, "date_mismatch"))

    def test_schedule_changes_match_within_bounded_time_window(self):
        app = app_event(start="2026-12-01T01:15:00Z")
        source = source_event(start="2026-12-01T03:00:00Z")
        self.assertEqual(match_source_event(app, [source])[2], "team_time")
        source["commence_time"] = "2026-12-04T03:00:00Z"
        self.assertIsNone(match_source_event(app, [source])[0])

    def test_schedule_time_must_include_utc_offset(self):
        with self.assertRaises(ValueError):
            make_event(app_event(start="2026-12-01T01:15:00"), source_event(), False, "team_time", STAMP)
        with self.assertRaises(ValueError):
            make_event(app_event(start="tomorrow evening"), source_event(), False, "team_time", STAMP)

    def test_missing_source_data_distinguishes_unmatched_and_insufficient(self):
        missing, _, _ = match_source_event(app_event(), [])
        event = make_event(app_event(), missing, False, "unmatched_event", STAMP)
        self.assertTrue(all(market["status"] == "unmatched_event" for market in event["markets"].values()))
        src = source_event()
        src["markets"]["spread"] = {"status": "insufficient_data"}
        event = make_event(app_event(), src, False, "team_time", STAMP)
        self.assertEqual(event["markets"]["spread"]["status"], "insufficient_data")
        self.assertEqual(event["markets"]["total"]["status"], "not_available")

    def test_fetch_error_and_parse_error_preserve_last_good_as_stale(self):
        prior_event = make_event(app_event(), source_event(), False, "team_time", "2026-11-29T18:00:00Z")
        prior_event["markets"]["moneyline"]["fetched_at"] = "2026-11-29T18:00:00Z"
        prior = {"events": [prior_event]}
        failed_source = source_event()
        failed_source["markets"]["moneyline"] = {"status": "fetch_error"}
        current = make_event(app_event(), failed_source, False, "team_time", STAMP, prior)
        market = current["markets"]["moneyline"]
        self.assertEqual(market["status"], "stale")
        self.assertEqual(market["previous_status"], "fetch_error")
        self.assertEqual(market["fetched_at"], "2026-11-29T18:00:00Z")
        malformed_source = source_event()
        malformed_source["markets"]["moneyline"]["home"]["sharp_pct"] = "not numeric"
        parsed = make_event(app_event(), malformed_source, False, "team_time", STAMP, prior)
        self.assertEqual(parsed["markets"]["moneyline"]["status"], "stale")
        self.assertEqual(parsed["markets"]["moneyline"]["previous_status"], "parse_error")

    def test_one_sport_feed_failure_does_not_block_another_sport(self):
        nfl = app_event("nfl", "nfl-rtm")
        nba = app_event("nba", "nba-rtm", "Boston Celtics", "New York Knicks")
        nba_source = source_event("nba", "nba-src", "Boston Celtics", "New York Knicks")
        previous_nfl = make_event(nfl, source_event("nfl", "nfl-src"), False, "team_time", "2026-11-29T18:00:00Z")
        previous_nfl["markets"]["moneyline"]["fetched_at"] = "2026-11-29T18:00:00Z"
        payloads, issues = build_payloads(
            [nfl, nba], [nba_source], NOW, False, {"nfl", "nba"},
            {"nfl": {"events": [previous_nfl]}}, source_failures={"nfl": "fetch_error"},
        )
        self.assertEqual(payloads["nfl"]["events"][0]["markets"]["moneyline"]["status"], "stale")
        self.assertEqual(payloads["nba"]["events"][0]["markets"]["moneyline"]["status"], "available")
        self.assertTrue(any("fetch_error: sport=nfl" in issue for issue in issues))

    def test_rate_limit_retry_after_and_exponential_backoff_are_bounded(self):
        self.assertEqual(retry_delay(0, "17"), 17)
        self.assertEqual(retry_delay(2, "999"), 120)
        self.assertEqual(retry_delay(3, None), 8)
        fixed_now = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
        self.assertEqual(retry_delay(0, "Mon, 30 Nov 2026 18:00:09 GMT", fixed_now), 9)

    def test_offseason_has_empty_sport_datasets(self):
        payloads, issues = build_payloads([], [], NOW, False, set(SPORTS))
        self.assertEqual(len(payloads), 7)
        self.assertTrue(all(payload["events"] == [] and payload["event_count"] == 0 for payload in payloads.values()))
        self.assertEqual(issues, [])

    def test_upcoming_window_is_seven_days_for_nfl_cfb_and_two_days_otherwise(self):
        events = [
            app_event("nfl", "nfl-3d", start="2026-12-03T18:00:00Z"),
            app_event("cfb", "cfb-3d", start="2026-12-03T18:00:00Z"),
            app_event("nba", "nba-2d", start="2026-12-02T18:00:00Z"),
            app_event("nba", "nba-3d", start="2026-12-03T18:00:00Z"),
            app_event("ncaab", "ncaab-3d", start="2026-12-03T18:00:00Z"),
        ]
        payloads, _ = build_payloads(events, [], NOW, False, {"nfl", "cfb", "nba", "ncaab"})
        self.assertEqual({event["event_id"] for event in payloads["nfl"]["events"]}, {"nfl-3d"})
        self.assertEqual({event["event_id"] for event in payloads["cfb"]["events"]}, {"cfb-3d"})
        self.assertEqual({event["event_id"] for event in payloads["nba"]["events"]}, {"nba-2d"})
        self.assertEqual(payloads["ncaab"]["events"], [])

    def test_completed_events_are_skipped_unless_historical_is_enabled(self):
        final = app_event(start="2026-11-30T12:00:00Z", status="final")
        normal, _ = build_payloads([final], [], NOW, False, {"nfl"})
        historical, _ = build_payloads([final], [], NOW, True, {"nfl"})
        self.assertEqual(normal["nfl"]["events"], [])
        self.assertEqual(len(historical["nfl"]["events"]), 1)

    def test_duplicate_event_ids_are_only_emitted_once(self):
        duplicate = app_event()
        payloads, issues = build_payloads([duplicate, duplicate], [], NOW, False, {"nfl"})
        self.assertEqual(len(payloads["nfl"]["events"]), 1)
        self.assertTrue(any("duplicate RTM event" in item for item in issues))

    def test_duplicate_matchups_with_different_ids_are_not_published_twice(self):
        first = app_event(event_id="game-a")
        second = app_event(event_id="game-b")
        payloads, issues = build_payloads([first, second], [], NOW, False, {"nfl"})
        self.assertEqual(len(payloads["nfl"]["events"]), 1)
        self.assertTrue(any("duplicate RTM matchup" in item for item in issues))

    def test_invalid_json_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.json"
            path.write_text("{bad", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_json(path)
            path.write_text("<html>access denied</html>", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_json(path)

    def test_validation_rejects_bad_percentages_and_nonfinite_json(self):
        payloads, _ = build_payloads([app_event()], [source_event()], NOW, False, {"nfl"})
        payload = payloads["nfl"]
        payload["events"][0]["markets"]["moneyline"]["home"]["sharp_pct"] = 101
        self.assertTrue(any("percentage outside" in error for error in validate_dataset(payload)))
        payload["events"][0]["markets"]["moneyline"]["home"]["sharp_pct"] = float("nan")
        self.assertTrue(any("finite number" in error for error in validate_dataset(payload)))

    def test_write_output_creates_all_consistent_sport_files_and_index(self):
        payloads, issues = build_payloads([app_event()], [source_event()], NOW, False, set(SPORTS))
        with tempfile.TemporaryDirectory() as tmp:
            index = write_output(payloads, Path(tmp), issues, STAMP)
            base = Path(tmp) / "sharp-tracker" / "v1"
            self.assertTrue((base / "index.json").exists())
            for sport in SPORTS:
                path = base / f"{sport}.json"
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(data["sport"], sport)
                self.assertEqual(validate_dataset(data), [])
            self.assertEqual(index["sports"]["nfl"]["event_count"], 1)
            self.assertEqual(index["sports"]["cfb"]["event_count"], 0)


if __name__ == "__main__":
    unittest.main()

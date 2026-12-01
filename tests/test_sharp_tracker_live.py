import unittest
from datetime import datetime, timezone

from scripts.sharp_tracker_live import (
    event_is_in_window, market_url_changed_to_analysis, needs_analysis_navigation, parse_market_links,
    parse_market_page, parse_schedule, retry_wait,
    same_teams, team_keys,
)


class SharpTrackerLiveParserTests(unittest.TestCase):
    def test_live_collection_uses_seven_day_nfl_cfb_and_two_day_other_windows(self):
        now = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
        self.assertTrue(event_is_in_window({"sport": "nfl", "commence_time": "2026-12-07T18:00:00Z"}, now))
        self.assertTrue(event_is_in_window({"sport": "cfb", "commence_time": "2026-12-07T18:00:00Z"}, now))
        self.assertTrue(event_is_in_window({"sport": "nba", "commence_time": "2026-12-02T18:00:00Z"}, now))
        self.assertFalse(event_is_in_window({"sport": "nba", "commence_time": "2026-12-02T18:00:01Z"}, now))
        self.assertFalse(event_is_in_window({"sport": "nhl", "commence_time": "2026-12-03T18:00:00Z"}, now))

    def test_schedule_cards_capture_source_route_teams_and_utc_start(self):
        html = '''
        <a href="/leagues/nfl/2026-12-01/bills-vs-jets">
          <span title="Buffalo Bills">BUF</span>
          <span title="New York Jets">NYJ</span>
          <time datetime="2026-12-02T01:15:00Z">7:15 PM</time>
        </a>
        <a href="/leagues/nfl/team/buffalo-bills"><span title="ignore">Ignore</span></a>
        '''
        events = parse_schedule(html, "nfl")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["home_team"], "Buffalo Bills")
        self.assertEqual(events[0]["away_team"], "New York Jets")
        self.assertEqual(events[0]["commence_time"], "2026-12-02T01:15:00Z")
        self.assertEqual(events[0]["source_event_id"], "/leagues/nfl/2026-12-01/bills-vs-jets")

    def test_analysis_links_are_discovered_and_mapped_to_full_game_markets(self):
        html = '''
        <a href="/leagues/mlb/2026-07-04/yankees-vs-red-sox/analysis/moneyline">ML</a>
        <a href="/leagues/mlb/2026-07-04/yankees-vs-red-sox/analysis/point-spread">Spread</a>
        <a href="/leagues/mlb/2026-07-04/yankees-vs-red-sox/analysis/total">Total</a>
        <a href="https://other.example/leagues/mlb/2026-07-04/game/analysis/total">Ignore</a>
        '''
        links = parse_market_links(html, "https://www.juicereel.com/leagues/mlb/2026-07-04/yankees-vs-red-sox")
        self.assertEqual(set(links), {"moneyline", "spread", "total"})
        self.assertIn("/analysis/point-spread", links["spread"])
        self.assertTrue(all(url.startswith("https://www.juicereel.com/") for url in links.values()))

    def test_analysis_routes_win_over_sportsbook_market_routes(self):
        html = '''
        <a href="/leagues/nba/2026-12-01/hawks-vs-heat/markets/moneyline">Moneyline odds</a>
        <a href="/leagues/nba/2026-12-01/hawks-vs-heat/markets/total-points">Total odds</a>
        <a href="/leagues/nba/2026-12-01/hawks-vs-heat/analysis/moneyline">Moneyline analysis</a>
        <a href="/leagues/nba/2026-12-01/hawks-vs-heat/analysis/point-spread">Spread analysis</a>
        <a href="/leagues/nba/2026-12-01/hawks-vs-heat/analysis/total-points">Total analysis</a>
        '''
        links = parse_market_links(
            html,
            "https://www.juicereel.com/leagues/nba/2026-12-01/hawks-vs-heat",
        )
        self.assertEqual(links["moneyline"].rsplit("/", 1)[-1], "moneyline")
        self.assertIn("/analysis/moneyline", links["moneyline"])
        self.assertIn("/analysis/total-points", links["total"])

    def test_event_page_with_three_links_still_navigates_when_two_are_odds_pages(self):
        links = {
            "moneyline": "https://www.juicereel.com/event/markets/moneyline",
            "spread": "https://www.juicereel.com/event/analysis/point-spread",
            "total": "https://www.juicereel.com/event/markets/total-points",
        }
        self.assertTrue(needs_analysis_navigation(links))
        analysis_links = {key: value.replace("/markets/", "/analysis/") for key, value in links.items()}
        self.assertFalse(needs_analysis_navigation(analysis_links))

    def test_corrected_analysis_routes_refresh_cached_odds_only_data_immediately(self):
        previous = {"source_url": "https://www.juicereel.com/event/markets/moneyline"}
        self.assertTrue(market_url_changed_to_analysis(
            previous,
            "https://www.juicereel.com/event/analysis/moneyline",
        ))
        self.assertFalse(market_url_changed_to_analysis(
            {"source_url": "https://www.juicereel.com/event/analysis/moneyline"},
            "https://www.juicereel.com/event/analysis/moneyline",
        ))

    def test_league_specific_market_names_map_to_the_three_full_game_markets(self):
        html = '''
        <a href="/leagues/nhl/2026-11-30/hurricanes-vs-rangers/analysis/puck-line">Puck line</a>
        <a href="/leagues/nhl/2026-11-30/hurricanes-vs-rangers/analysis/moneyline">Moneyline</a>
        <a href="/leagues/nhl/2026-11-30/hurricanes-vs-rangers/analysis/total-goals">Total goals</a>
        <a href="/leagues/nba/2026-11-30/game/analysis/player-total-points">Player prop</a>
        '''
        links = parse_market_links(html, "https://www.juicereel.com/leagues/nhl/2026-11-30/hurricanes-vs-rangers")
        self.assertEqual(set(links), {"moneyline", "spread", "total"})
        self.assertIn("puck-line", links["spread"])
        self.assertIn("total-goals", links["total"])

    def test_market_parser_preserves_precise_bettor_splits_and_public_fields(self):
        html = '''
        <section aria-labelledby="splits-title">
          <p>1,527<!-- --> tracked bets on <!-- -->New York Jets vs Buffalo Bills<!-- --> Moneyline</p>
          <div role="img" aria-label="Share of bets: Buffalo Bills 61%, New York Jets 39%">
            <span style="width:61.2381%"></span><span style="width:38.7619%"></span>
          </div>
          <div role="img" aria-label="Share of money: Buffalo Bills 70%, New York Jets 30%">
            <span style="width:70.125%"></span><span style="width:29.875%"></span>
          </div>
        </section>
        <section aria-labelledby="money-title">
          <p>On this market: <strong>$12,340</strong></p>
          <table><tbody>
            <tr><th>Buffalo Bills</th><td>$8,650</td><td>1,001</td><td>$8</td></tr>
            <tr><th>New York Jets</th><td>$3,690</td><td>526</td><td>$7</td></tr>
          </tbody></table>
        </section>
        <section aria-labelledby="sharpmush-title">
          <div>Best-ranked group · 70 bets</div><div>Worst-ranked group · 62 bets</div>
          <div role="img" aria-label="Best-ranked group: Buffalo Bills 75%, New York Jets 25%">
            <span style="width:74.825%"></span><span style="width:25.175%"></span>
          </div>
          <div role="img" aria-label="Worst-ranked group: Buffalo Bills 35%, New York Jets 65%">
            <span style="width:35.375%"></span><span style="width:64.625%"></span>
          </div>
          <div role="img" aria-label="SharpMush difference: 39.5 pp; Buffalo Bills"><span></span></div>
        </section>
        '''
        market = parse_market_page(
            html, "moneyline", "Buffalo Bills", "New York Jets",
            "https://www.juicereel.com/leagues/nfl/game/analysis/moneyline", "2026-11-30T18:00:00Z",
        )
        self.assertEqual(market["status"], "available")
        self.assertEqual(market["home"]["sharp_pct"], 74.825)
        self.assertEqual(market["home"]["mush_pct"], 35.375)
        self.assertEqual(market["home"]["public_bet_pct"], 61.2381)
        self.assertEqual(market["home"]["money_pct"], 70.125)
        self.assertEqual(market["home"]["money_risked"], 8650)
        self.assertEqual(market["sharp_bet_count"], 70)
        self.assertEqual(market["mush_bet_count"], 62)
        self.assertEqual(market["ranked_bet_count"], 132)
        self.assertEqual(market["total_bet_count"], 1527)
        self.assertEqual(market["total_money_risked"], 12340)
        self.assertEqual(market["favored_selection"], "home")
        self.assertEqual(market["source_differential"], 39.5)

    def test_total_market_maps_over_under_by_label_and_does_not_fabricate_line(self):
        html = '''
        <section aria-labelledby="splits-title">
          <p>200 tracked bets on Over Under Total</p>
          <div role="img" aria-label="Share of bets: Under 55%, Over 45%">
            <span style="width:55%"></span><span style="width:45%"></span>
          </div>
          <div role="img" aria-label="Share of money: Under 60%, Over 40%">
            <span style="width:60%"></span><span style="width:40%"></span>
          </div>
        </section>
        <section aria-labelledby="sharpmush-title">
          <div>Best-ranked group · 25 bets</div><div>Worst-ranked group · 20 bets</div>
          <div role="img" aria-label="Best-ranked group: Under 70%, Over 30%">
            <span style="width:70%"></span><span style="width:30%"></span>
          </div>
          <div role="img" aria-label="Worst-ranked group: Under 40%, Over 60%">
            <span style="width:40%"></span><span style="width:60%"></span>
          </div>
          <div role="img" aria-label="SharpMush difference: 30 pp; Under"><span></span></div>
        </section>
        '''
        market = parse_market_page(html, "total", "Away Team", "Home Team", "https://www.juicereel.com/analysis/total", "2026-11-30T18:00:00Z")
        self.assertEqual(market["over"]["sharp_pct"], 30)
        self.assertEqual(market["under"]["sharp_pct"], 70)
        self.assertEqual(market["under"]["public_bet_pct"], 55)
        self.assertEqual(market["favored_selection"], "under")
        self.assertIsNone(market["line"])
        self.assertEqual(market["market_scope"], "market_level")

    def test_inconsistent_source_percentages_are_flagged_without_being_rewritten(self):
        html = '''
        <section aria-labelledby="splits-title">
          <div role="img" aria-label="Share of bets: Away Team 30%, Home Team 60%">
            <span style="width:30%"></span><span style="width:60%"></span>
          </div>
        </section>
        <section aria-labelledby="sharpmush-title">
          <div role="img" aria-label="Best-ranked group: Away Team 50%, Home Team 50%">
            <span style="width:50%"></span><span style="width:50%"></span>
          </div>
          <div role="img" aria-label="Worst-ranked group: Away Team 50%, Home Team 50%">
            <span style="width:50%"></span><span style="width:50%"></span>
          </div>
        </section>
        '''
        market = parse_market_page(html, "moneyline", "Away Team", "Home Team", "https://www.juicereel.com/analysis/moneyline", "2026-11-30T18:00:00Z")
        self.assertEqual(market["status"], "parse_error")
        self.assertEqual(market["home"]["public_bet_pct"], 30)
        self.assertEqual(market["away"]["public_bet_pct"], 60)
        self.assertTrue(any("sum to 90" in error for error in market["validation_errors"]))

    def test_retry_after_is_respected_and_bounded(self):
        self.assertEqual(retry_wait(1, "17"), 17)
        self.assertEqual(retry_wait(1, "999"), 120)
        self.assertEqual(retry_wait(2), 4)

    def test_mascot_suffixes_and_explicit_aliases_match_exact_identities(self):
        self.assertIn("oklahoma state", team_keys("Oklahoma State Cowboys"))
        self.assertEqual(same_teams(
            {"sport": "cfb", "home_team": "UCF", "away_team": "App State"},
            {"sport": "cfb", "home_team": "Appalachian State Mountaineers", "away_team": "UCF Knights"},
        ), (True, True))
        self.assertNotEqual(team_keys("Miami (OH)"), team_keys("Miami Hurricanes"))

    def test_cfb_state_abbreviations_and_miami_florida_alias_match_without_false_pairings(self):
        self.assertEqual(same_teams(
            {"sport": "cfb", "home_team": "Wake Forest", "away_team": "Miami (FL)"},
            {"sport": "ncaaf", "home_team": "Miami Hurricanes", "away_team": "Wake Forest Demon Deacons"},
        ), (True, True))
        self.assertEqual(same_teams(
            {"sport": "cfb", "home_team": "San Diego St.", "away_team": "Boise St."},
            {"sport": "ncaaf", "home_team": "Boise State Broncos", "away_team": "San Diego State Aztecs"},
        ), (True, True))
        self.assertEqual(same_teams(
            {"sport": "cfb", "home_team": "Jacksonville State", "away_team": "Liberty"},
            {"sport": "ncaaf", "home_team": "Jackson State Tigers", "away_team": "Liberty Flames"},
        )[0], False)

    def test_known_ncaab_display_name_variants_share_the_same_team_identity(self):
        cases = [
            ("University at Albany", "Albany Great Danes"),
            ("NC St.", "North Carolina State Wolfpack"),
            ("Miami (FL)", "Miami Hurricanes"),
            ("LSU New Orleans", "New Orleans Privateers"),
            ("Hawai'i", "Hawaii Rainbow Warriors"),
            ("Army West Point", "Army Black Knights"),
            ("IUPUI", "IU Indianapolis Jaguars"),
            ("Massachusetts Lowell", "UMass Lowell River Hawks"),
            ("Tennessee-Martin", "UT Martin Skyhawks"),
            ("Queens NC", "Queens University Royals"),
            ("Detroit", "Detroit Mercy Titans"),
            ("FIU", "FIU Golden Panthers"),
            ("Delaware", "Delaware Fightin' Blue Hens"),
            ("LIU", "LIU Brooklyn Sharks"),
            ("Utah", "Utah Runnin' Utes"),
            ("UNLV", "UNLV Runnin' Rebels"),
        ]
        for app_name, source_name in cases:
            with self.subTest(app_name=app_name, source_name=source_name):
                self.assertTrue(team_keys(app_name, sport="ncaab") & team_keys(source_name, sport="ncaab"))


if __name__ == "__main__":
    unittest.main()

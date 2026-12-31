import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from publish_propline_game_odds import book_rows, fetch_current, board_card, publish_daily_boards, read_json, write_json


class DailyBoardTest(unittest.TestCase):
    def test_bulk_request_includes_book_ids_and_selection_links(self):
        with patch('publish_propline_game_odds.request_json', return_value=[]) as request:
            self.assertEqual(fetch_current('basketball_nba', 'key', deadline=100), [])
        params = parse_qs(urlparse(request.call_args.args[0]).query)
        self.assertEqual(params['includeBookIds'], ['true'])
        self.assertEqual(params['includeLinks'], ['true'])

    def test_only_current_side_and_market_get_their_selection_id(self):
        link = 'https://sportsbook.fanduel.com/event/123'
        event = {'id': '1', 'away_team': 'Team A', 'home_team': 'Team B', 'bookmakers': [
            {'key': 'fanduel', 'link': link, 'markets': [
                {'key': 'spreads', 'outcomes': [
                    {'name': 'Team A', 'point': -5, 'price': -110, 'outcome_id': 123},
                    {'name': 'Team B', 'point': 5, 'price': -112, 'outcome_id': '456'},
                ]},
                {'key': 'totals', 'outcomes': [
                    {'name': 'Over', 'point': 225.5, 'price': -111, 'outcome_id': '789'},
                    {'name': 'Under', 'point': 225.5, 'price': -109, 'outcome_id': '987'},
                ]},
            ]},
        ]}
        row, = book_rows(event)
        self.assertEqual(row['link'], link)
        self.assertEqual(row['selectionIds'], {
            'spreadAway': '123', 'spreadHome': '456', 'totalOver': '789', 'totalUnder': '987',
        })

    def test_board_matches_history_without_republishing_history(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            directory = root / 'game-odds/nhl'
            stamp = '2026-12-22T02:05:00Z'
            carried = dict(event_id='8', sport='nhl', commence_time='2026-12-22T01:21:00Z',
                           current={'awaySpread': 0, 'homeML': None}, opening={'total': 6},
                           books=[{'key': 'test'}], history=[1, 2], historySnapshots=[3])
            new = dict(carried, event_id='9', commence_time='2026-12-22T06:00:00Z')
            write_json(directory / 'events/8.json', carried)
            write_json(directory / 'cards/2026-12-19.json', {})
            days = publish_daily_boards(root, 'nhl', [new, carried], {'9': board_card(new)}, stamp)
            self.assertEqual(days, ['2026-12-21', '2026-12-22'])
            for day, source in zip(days, (carried, new)):
                board = read_json(directory / f'cards/{day}.json')
                self.assertEqual((board['game_date'], board['updated_at'], board['sport']), (day, stamp, 'nhl'))
                self.assertEqual(len(board['games']), 1)
                row = board['games'][0]
                for field in ('event_id', 'current', 'opening', 'books'):
                    self.assertEqual(row[field], source[field])
                for field in ('history', 'historySnapshots', 'bookmakers'):
                    self.assertNotIn(field, row)
            self.assertFalse((directory / 'cards/2026-12-19.json').exists())
            self.assertEqual(read_json(directory / 'events/8.json'), carried)

    def test_summer_midnight_and_unavailable_carried_event(self):
        with TemporaryDirectory() as folder:
            rows = [{'event_id': str(i), 'commence_time': t} for i, t in enumerate([
                '2026-06-01T04:59:00Z', '2026-06-01T05:00:00Z', '2026-06-03T05:00:00Z'])]
            days = publish_daily_boards(Path(folder), 'nba', rows, {r['event_id']: r for r in rows[:2]}, 'stamp')
            self.assertEqual(days, ['2026-05-31', '2026-06-01'])

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from publish_propline_game_odds import board_card, publish_daily_boards, read_json, write_json


class DailyBoardTest(unittest.TestCase):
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

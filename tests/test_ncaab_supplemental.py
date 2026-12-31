import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'action' / 'scripts'))
from ncaab_school_stats import school_rows

with patch.dict(os.environ, NCAAB_PROP_CENTER_OUTPUT_DIR='output'):
    import publish_ncaab_prop_center as stats


class SupplementalStats(unittest.TestCase):
    def test_keep_separate_ids_even_when_an_abbreviation_collides(self):
        common = dict(team_abbreviation='DUP', game_date='2026-11-14', team_home_away='away')
        d1 = dict(common, team_id='1', game_id='a', team_score=91, opponent_team_score=74)
        extra = dict(common, team_id='2075', game_id='b', team_score=80, opponent_team_score=70)
        rows = [d1, extra, dict(extra, game_id='c', team_score=None)]
        with patch.object(stats, 'DIVISION_ONE_TEAM_IDS', {'1'}):
            self.assertEqual(stats.build_team_profiles(rows), stats.build_team_profiles([d1]))
            profiles = stats.build_team_profiles(rows, supplemental=True)
        self.assertEqual(list(profiles), ['2075'])
        frame = profiles['2075']['all']
        self.assertEqual(frame['games'], 1)
        self.assertFalse(frame['ranks'])
        self.assertEqual(frame['values']['pointsPerGame'], 80)
        self.assertEqual(frame['values']['pointsAllowedPerGame'], 70)
        self.assertIsNone(frame['values']['pace'])
        self.assertIsNone(frame['values']['opponentFieldGoalPct'])
        with TemporaryDirectory() as folder:
            out = Path(folder)
            self.assertEqual(stats.publish_supplemental_teams(out, 2027, profiles), {'2075': 1})
            item = out / 'supplemental/2027/2075.json'
            self.assertEqual(json.loads(item.read_text())['profile']['all'], frame)
            self.assertEqual(stats.publish_supplemental_teams(out, 2027, {}), {})
            self.assertFalse(item.exists())

    def test_school_log_rejects_other_season_and_verifies_final_score(self):
        html = """<title>2026-27 team</title>
        <table><tr><th>Date</th><th>Opponent</th><th>Score</th><th>fg</th>
        <th>3pt</th><th>ft</th><th>pts</th></tr>
        <tr><td>Nov 14</td><td>at Hope</td><td>W, 80-70</td><td>30-60</td>
        <td>8-20</td><td>12-15</td><td>80</td></tr></table>"""
        result, = school_rows(html, '2075', 2027)
        self.assertEqual(result['game_date'], '2026-11-14')
        self.assertEqual(result['team_home_away'], 'away')
        self.assertEqual(result['opponent_team_score'], 70)
        with self.assertRaises(ValueError):
            school_rows(html, '2075', 2026)
        with self.assertRaises(ValueError):
            school_rows(html.replace('80-70', '81-70'), '2075', 2027)

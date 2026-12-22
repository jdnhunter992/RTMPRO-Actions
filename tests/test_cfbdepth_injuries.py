import json
import unittest
from unittest.mock import patch

from scripts import cfbdepth_injuries as injuries


class SheetRefreshTests(unittest.TestCase):
    def test_html_retry_recovers(self):
        body = json.dumps({'success': True, 'rows': []})
        with patch.object(injuries, 'fetch', side_effect=['<html>not a report', body]), patch.object(injuries.time, 'sleep'):
            self.assertTrue(injuries.fetch_sheet('test')['success'])

    def test_second_probe_allows_isolated_failure(self):
        teams = [{'slug': 'a'}, {'slug': 'b'}, {'slug': 'c'}]
        with patch.object(injuries, 'fetch', side_effect=['<html>', '', '{"valid": true}']) as fetch, patch.object(injuries.time, 'sleep'):
            team, result = injuries.probe_reports(teams, lambda t: injuries.fetch_sheet(t['slug']))
            self.assertEqual(team['slug'], 'b')
            self.assertTrue(result['valid'])
            self.assertEqual(fetch.call_count, 3)

    def test_shared_failure_stops_before_fanout_and_does_not_log_html(self):
        teams = [{'slug': str(i)} for i in range(138)]
        with patch.object(injuries, 'fetch', return_value='<html>private redirect') as fetch, patch.object(injuries.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'remains unchanged') as ctx:
                injuries.probe_reports(teams, lambda t: injuries.fetch_sheet(t['slug']))
            self.assertEqual(fetch.call_count, 4)
            self.assertNotIn('private redirect', str(ctx.exception))

    def test_explicit_zero_and_absent_headers(self):
        team = {'schoolName': 'School', 'slug': 'school'}
        with self.assertRaisesRegex(ValueError, 'Missing player header'):
            injuries.parse({'success': True, 'rows': []}, team)
        data = injuries.parse({'success': True, 'rows': [
            {'Col1': '#:', 'Col2': 0, 'Col6': 0}, {'Col1': 'Player Name'},
        ]}, team)
        self.assertEqual(data['summary']['reported_count'], 0)
        self.assertEqual(data['summary']['impact'], 0)
        self.assertIsNone(data['summary']['new_count'])


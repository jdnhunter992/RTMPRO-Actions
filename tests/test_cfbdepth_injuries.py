import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from scripts import cfbdepth_injuries as injuries


def team(i):
    return {'slug': 'team-' + str(i), 'schoolName': 'School ' + str(i),
            'spreadsheetId': f'sheet{i}', 'injuryReport': str(i+1)}


def report(t, status=200):
    return {'slug': t['slug'], 'status': status, 'payload': {'success': True, 'rows': [
        {'Col1': '#:', 'Col2': 1, 'Col6': 1.7},
        {'Col1': 'Player Name', 'Col2': 'Status', 'Col3': 'Pos'},
        {'Col1': 'A. Player', 'Col2': 'Out', 'Col3': 'QB'},
        {'Col1': 'B. Player', 'Col2': 'Cleared', 'Col3': 'WR'},
    ]}}


def old_reports(teams):
    return {t['slug']: {'team_slug': t['slug'], 'team_name': t['schoolName'],
                         'fetched_at': '2026-12-31T08:06:00Z', 'active': [{'player': 'Prior'}],
                         'cleared_history': []} for t in teams}


class SheetRefreshTests(unittest.TestCase):
    def test_browserless_retry_and_no_direct_sheet_requests(self):
        good = json.dumps({'data': {'reports': [report(team(0))]}}).encode()
        with patch.dict(os.environ, {'BROWSERLESS_TOKEN': 'a+secret/id'}), \
             patch.object(injuries.urllib.request, 'urlopen', side_effect=[io.BytesIO(b'<html>'), io.BytesIO(good)]) as fetch, \
             patch.object(injuries.time, 'sleep'):
            row, = injuries.read_batch([team(0)])
            self.assertEqual(len(injuries.read_report(team(0), row)['active']), 1)
            self.assertEqual(fetch.call_count, 2)
            for call in fetch.call_args_list:
                req = call.args[0]
                url = urlparse(req.full_url)
                self.assertEqual(url.hostname, 'production-sfo.browserless.io')
                self.assertEqual(url.path, '/function')
                self.assertEqual(parse_qs(url.query)['token'], ['a+secret/id'])
                self.assertNotIn('a+secret/id', req.data.decode())
                self.assertEqual(json.loads(req.data)['context']['teams'][0]['slug'], 'team-0')

    def test_browserless_credentials_fail_explicitly_without_exposing_secrets(self):
        with patch.dict(os.environ, {'BROWSERLESS_TOKEN': ''}):
            with self.assertRaisesRegex(RuntimeError, 'BROWSERLESS_TOKEN'):
                injuries.read_batch([team(0)])
        error = HTTPError('https://example.test?token=private', 401, 'private', {}, None)
        with patch.dict(os.environ, {'BROWSERLESS_TOKEN': 'private'}), \
             patch.object(injuries.urllib.request, 'urlopen', side_effect=error) as fetch:
            with self.assertRaisesRegex(RuntimeError, 'authorization') as ctx:
                injuries.read_batch([team(0)])
            self.assertNotIn('private', str(ctx.exception))
            self.assertEqual(fetch.call_count, 1)

    def test_remainder_of_short_session_resumes_in_order(self):
        responses = [{'reports': [report(team(0))]}, {'reports': [report(team(1))]}]
        with patch.object(injuries, 'browserless', side_effect=responses) as fetch:
            self.assertEqual(injuries.read_batch([team(0), team(1)]), [report(team(0)), report(team(1))])
            self.assertEqual(len(fetch.call_args.args[0]['teams']), 1)
        with patch.object(injuries, 'browserless', return_value={'reports': [report(team(3))]}):
            with self.assertRaisesRegex(injuries.SourceUnavailable, 'unexpected team'):
                injuries.read_batch([team(0)])

    def test_second_probe_allows_isolated_failure_and_retries_only_failed_team(self):
        teams = [team(i) for i in range(3)]
        responses = [[report(team(0), 502)], [report(team(1))], [report(team(2))], [report(team(0))]]
        with patch.object(injuries, 'read_batch', side_effect=responses) as fetch, patch.object(injuries.time, 'sleep'):
            data = injuries.build_snapshot(teams, teams, {}, 2)
            self.assertTrue(data['complete'])
            self.assertEqual(data['refreshed_teams'], 3)
            self.assertEqual(fetch.call_args.args[0], [team(0)])
            self.assertEqual(data['teams'][0]['cleared_history'][0]['player'], 'B. Player')

    def test_shared_failure_stops_before_fanout_and_does_not_log_html(self):
        teams = [team(i) for i in range(138)]
        with patch.object(injuries, 'read_batch', side_effect=[
                [{'status': 200, 'payload': '<html>private redirect'}], [report(team(1), 502)]
        ]) as fetch:
            with self.assertRaisesRegex(injuries.SourceUnavailable, 'initial probes') as ctx:
                injuries.refresh(teams, 2)
            self.assertEqual(fetch.call_count, 2)
            self.assertNotIn('private redirect', str(ctx.exception))

    def test_restricted_access_stops_and_keeps_exact_old_snapshot(self):
        teams = [team(i) for i in range(138)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root/'injuries.json'
            old.write_text(json.dumps({'complete': True, 'teams': list(old_reports(teams).values())}))
            before = old.read_bytes()
            with patch.dict(os.environ, {'GITHUB_OUTPUT': tmp+'/outputs', 'GITHUB_STEP_SUMMARY': tmp+'/summary'}), \
                 patch('sys.argv', ['collector', '--out', tmp]), \
                 patch.object(injuries, 'browserless', side_effect=[
                    {'status':200, 'text': 'window.CFB_TEAMS = '+json.dumps(teams)+';'},
                    {'reports':[report(team(0),403)]}
                 ]) as call:
                self.assertEqual(injuries.main(), 0)
                self.assertEqual(call.call_count, 2)
                self.assertEqual((root/'outputs').read_text().strip(), 'ready=false')
                self.assertIn('403', (root/'summary').read_text())
                self.assertEqual(old.read_bytes(), before)

    def test_registry_denial_can_defer_only_with_a_verified_complete_snapshot(self):
        teams = [team(i) for i in range(138)]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'GITHUB_OUTPUT': tmp+'/outputs'}), \
                patch('sys.argv', ['collector', '--out', tmp]), \
                patch.object(injuries, 'browserless', return_value={'status': 403}) as fetch:
            root = Path(tmp)
            (root/'registry.json').write_text(json.dumps(teams))
            prior = list(old_reports(teams).values())
            for complete, rows in [(False, prior), (True, prior[:-1])]:
                (root/'injuries.json').write_text(json.dumps({'complete': complete, 'teams': rows}))
                with self.assertRaisesRegex(injuries.SourceUnavailable, '403'):
                    injuries.main()
                self.assertFalse((root/'outputs').exists())
            (root/'injuries.json').write_text(json.dumps({'complete': True, 'teams': prior}))
            fetch.reset_mock()
            self.assertEqual(injuries.main(), 0)
            fetch.assert_called_once_with({'registry': True})
            self.assertEqual((root/'outputs').read_text().strip(), 'ready=false')

    def test_partial_registry_does_not_remove_teams(self):
        teams = [team(i) for i in range(138)]
        with tempfile.TemporaryDirectory() as tmp, patch.object(injuries, 'browserless',
                return_value={'status': 200, 'text': json.dumps(teams[:120])}):
            (Path(tmp)/'registry.json').write_text(json.dumps(teams))
            self.assertEqual(injuries.load_registry(Path(tmp), len(teams)), teams)

    def test_replay_122_of_138_preserves_original_timestamp_and_requires_every_team(self):
        teams = [team(i) for i in range(138)]
        prior = old_reports(teams)
        def batch(chunk):
            return [report(t, 502 if int(t['slug'][5:]) >= 122 else 200) for t in chunk]
        with patch.object(injuries, 'read_batch', side_effect=batch), patch.object(injuries.time, 'sleep'), \
                redirect_stdout(io.StringIO()):
            result = injuries.build_snapshot(teams, teams, prior, 2)
            self.assertTrue(result['complete'])
            self.assertEqual((result['refreshed_teams'], result['stale_teams']), (122, 16))
            self.assertEqual(len(result['teams']), 138)
            retained = [t for t in result['teams'] if t.get('data_stale')]
            self.assertEqual(len(retained), 16)
            self.assertTrue(all(t['fetched_at'] == '2026-12-31T08:06:00Z' for t in retained))
            self.assertTrue(all(t['active'][0]['player'] == 'Prior' for t in retained))
            with self.assertRaisesRegex(ValueError, 'incomplete snapshot'):
                injuries.build_snapshot(teams, teams, {}, 2)

    def test_broad_outage_and_invalid_registry_cannot_replace_good_data(self):
        teams = [team(i) for i in range(138)]
        prior = old_reports(teams)
        with patch.object(injuries, 'refresh', return_value=({}, {k: 'missing' for k in prior})):
            with self.assertRaisesRegex(injuries.SourceUnavailable, 'Widespread'):
                injuries.build_snapshot(teams, teams, prior, 1)
        for invalid in [[team(0), team(0)], [{**team(0), 'slug':'../unexpected'}]]:
            with self.assertRaises(ValueError):
                injuries.validate_registry(invalid)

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


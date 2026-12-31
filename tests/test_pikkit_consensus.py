import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import collect
from scripts.stage_pikkit_consensus import stage


class ScheduleTests(unittest.TestCase):
    def test_utc_rollover_does_not_drop_evening_games_or_advance_football(self):
        now = dt.datetime.fromisoformat('2026-12-22T00:01:24+00:00')
        day, offset = collect.schedule_clock(now)
        self.assertEqual((day.isoformat(), offset), ('2026-12-21', -5))
        self.assertEqual(collect.resolve_week('NCAAFB', day), 16)
        self.assertEqual(collect.resolve_week('NCAAFB', day + dt.timedelta(days=1)), 17)
        self.assertEqual(collect.schedule_clock(now, -6)[1], -6)
        self.assertEqual(collect.schedule_clock(now, None, '2026-07-01')[1], -4)
        self.assertEqual(collect.schedule_clock(now.replace(hour=5))[0].day, 22)

    def test_flat_pages_count_games_without_header_and_deduplicate(self):
        from urllib.parse import urlparse, parse_qs
        seen = []

        def listing(path, token):
            query = parse_qs(urlparse(path).query)
            self.assertEqual(query['league'], ['ncaam'])
            offset = int(query['offset'][0])
            seen.append(offset)
            return [{'type': 'date'}] + [
                {'type': 'event', 'value': {'_id': str(i)}} for i in range(offset, min(65, offset + 20))
            ]

        events, pages = collect.discover_league('NCAAB', '2026-12-21', 'fixture', request=listing)
        self.assertEqual(seen, [0, 20, 40, 60])
        self.assertEqual((len(events), pages), (65, 4))
        events, pages = collect.discover_league('NCAAB', '2026-12-21', 'fixture',
            request=lambda *args: [{'type': 'event', 'value': {'_id': str(i)}} for i in range(20)])
        self.assertEqual((len(events), pages), (20, 2))

    def test_event_with_no_breakdowns_is_a_skip(self):
        with self.assertRaises(collect.NoCommunityData):
            collect.extract('one', {}, {'community': {}}, '2026-12-21T23:00:00Z')

    def test_empty_league_cannot_publish_a_successful_empty_index(self):
        info = {'league': {'short': 'NCAAM'}}
        event = {'event_info': info}
        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', {'PIKKIT_AUTH_TOKEN': 'fixture'}), \
                patch('sys.argv', ['collect.py', '--out', directory, '--leagues', 'NCAAB', '--delay', '0']), \
                patch.object(collect, 'discover_league', return_value=({'one': event}, 1)), \
                patch.object(collect, 'fetch_json', return_value={'community': None}):
            self.assertEqual(collect.main(), 1)
            self.assertFalse(list(Path(directory).glob('*.json')))


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.old = Path(folder.name) / 'prior'
        self.new = Path(folder.name) / 'fresh'

    def snapshot(self, folder, ids, timestamp):
        details = folder / 'events/nba'
        details.mkdir(parents=True, exist_ok=True)
        rows = []
        for name in ids:
            game = dict(event_id=name, league='NBA', start_time='2026-12-22T00:30:00Z',
                        captured_at=timestamp, detail_path=f'events/nba/{name}.json')
            rows.append(game)
            (folder / game['detail_path']).write_text(json.dumps(dict(game, complete=True, markets={'total': {'over': {'bet_pct': 42}}})))
        (folder / 'nba.json').write_text(json.dumps(dict(complete=True, events=rows, events_count=len(rows),
                                                        generated_at=timestamp, league='NBA')))

    def test_partial_refresh_retains_recent_details_and_expires_old_ones(self):
        self.snapshot(self.old, ['chi-mia', 'other'], '2026-12-21T23:02:21Z')
        self.snapshot(self.new, ['other', 'new'], '2026-12-22T00:01:24Z')
        stage(self.new, self.old)
        index = json.loads((self.old / 'nba.json').read_text())
        self.assertEqual(index['events_count'], 3)
        rows = {row['event_id']: row for row in index['events']}
        self.assertEqual(rows['chi-mia']['captured_at'], '2026-12-21T23:02:21Z')
        self.assertEqual(rows['other']['captured_at'], '2026-12-22T00:01:24Z')
        self.snapshot(self.new, ['later'], '2026-12-24T00:01:24Z')
        stage(self.new, self.old)
        self.assertEqual([p.stem for p in (self.old / 'events/nba').glob('*.json')], ['later'])

    def test_empty_refresh_preserves_previous_snapshot(self):
        self.snapshot(self.old, ['chi-mia'], '2026-12-21T23:02:21Z')
        self.snapshot(self.new, [], '2026-12-22T00:01:24Z')
        old = (self.old / 'nba.json').read_bytes()
        stage(self.new, self.old)
        self.assertEqual((self.old / 'nba.json').read_bytes(), old)
        self.assertTrue((self.old / 'events/nba/chi-mia.json').exists())

    def test_reject_invalid_and_duplicate_details(self):
        self.snapshot(self.new, ['one', 'one'], '2026-12-22T00:01:24Z')
        with self.assertRaises(ValueError):
            stage(self.new, self.old)
        self.snapshot(self.new, ['one'], '2026-12-22T00:01:24Z')
        (self.new / 'events/nba/one.json').write_text('{"complete":false}')
        with self.assertRaises(ValueError):
            stage(self.new, self.old)


class RecoverEventTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.old = Path(folder.name)/'old'
        self.new = Path(folder.name)/'new'
        self.now = dt.datetime.now(dt.timezone.utc)
        self.start = (self.now + dt.timedelta(hours=3)).isoformat()
        self.listing = dict(start_time=self.start, event_info={
            'league':{'short':'NCAAM'}, 'away':{'full':'Team A'}, 'home':{'full':'Team B'},
        })
        side = dict(bet_pct=.5, handle_pct=.5, bets=1, handle=10)
        self.good = {'community':{'breakdowns':{'spread':{'away':side, 'home':side}}}}
        self.error = collect.TransientSourceError('HTTP 503')

    def collect_slate(self, replies):
        args = ['collect.py', '--out', str(self.new), '--previous', str(self.old),
                '--leagues','NCAAB', '--delay','0','--event-delay-min','0','--event-delay-max','0']
        events = {'a':self.listing, 'b':self.listing}
        with patch.dict('os.environ', {'PIKKIT_AUTH_TOKEN':'fixture'}), patch('sys.argv',args), \
                patch.object(collect,'discover_league',return_value=(events, 1)), \
                patch.object(collect,'fetch_json',side_effect=replies) as request:
            self.assertEqual(collect.main(), 0)
            return [call.args[0].split('/')[-1] for call in request.call_args_list]

    def test_only_transient_service_errors_are_eligible(self):
        for status, transient in [(503,True), (401,False), (403,False), (429,False), (404,False)]:
            with self.subTest(status=status), patch.object(collect,'urlopen',
                    side_effect=HTTPError('fixture', status, 'error', {}, None)):
                with self.assertRaises(RuntimeError) as ctx:
                    collect.fetch_json('/event','fixture',attempts=1)
                self.assertEqual(isinstance(ctx.exception, collect.TransientSourceError), transient)

    def test_isolated_retry_does_not_repeat_good_events(self):
        self.assertEqual(self.collect_slate([self.error,self.good,self.good]), ['a','b','a'])
        self.assertEqual(json.loads((self.new/'ncaab.json').read_text())['events_count'], 2)

    def test_exact_cached_event_retains_original_timestamp_and_content(self):
        self.collect_slate([self.good,self.good])
        stage(self.new,self.old)
        saved = self.old/'events/ncaab/a.json'
        before = saved.read_bytes()
        self.assertEqual(self.collect_slate([self.error,self.good,self.error]), ['a','b','a'])
        stage(self.new,self.old)
        self.assertEqual(saved.read_bytes(),before)
        self.assertEqual(json.loads((self.old/'ncaab.json').read_text())['events_count'], 2)
        self.assertIsNone(collect.prior_event(self.old, 'a', self.listing, self.now+dt.timedelta(hours=40)))
        wrong = {**self.listing, 'start_time': (self.now+dt.timedelta(hours=1)).isoformat()}
        self.assertIsNone(collect.prior_event(self.old, 'a', wrong, self.now+dt.timedelta(minutes=3)))
        wrong = {**self.listing, 'event_info':{**self.listing['event_info'], 'home':{'full':'Other'}}}
        self.assertIsNone(collect.prior_event(self.old, 'a', wrong, self.now+dt.timedelta(minutes=3)))

    def test_no_silent_loss_or_bad_data(self):
        with self.assertRaisesRegex(RuntimeError, 'No recent verified'):
            self.collect_slate([self.error,self.good,self.error])
        with self.assertRaisesRegex(RuntimeError, 'Widespread'):
            self.collect_slate([self.error,self.error])
        with self.assertRaises(ValueError):
            self.collect_slate([{'community':{'breakdowns':{'spread':{'home':{}}}}}, self.good])
        self.assertFalse(self.new.exists())

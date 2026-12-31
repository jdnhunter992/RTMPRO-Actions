import gzip
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from scripts import propline_http as http
from scripts import publish_propline as props
from scripts import publish_propline_game_odds as games


def response(data, compressed=True):
    content = json.dumps(data).encode()
    stream = io.BytesIO(gzip.compress(content) if compressed else content)
    stream.headers = {"Content-Encoding": "gzip"} if compressed else {}
    stream.status = 200
    return stream


def limited(wait, reason="daily_bandwidth_exceeded", compressed=False, **headers):
    data = {"detail": {"error": reason, "upgrade_url": "https://example.test/private-account"}}
    stream = response(data, compressed)
    return HTTPError("https://example.test", 429, "Too Many Requests",
                     {"Retry-After": str(wait), **stream.headers, **headers}, stream)


class PropLineTransportTests(unittest.TestCase):
    def test_bulk_history_and_capture_timing(self):
        events = [{"id": "game", "bookmakers": []}]
        history = {"bookmakers": [{"key": "example"}]}
        with patch.object(http.urllib.request, "urlopen", side_effect=[
            response(events), response({"events": events}), response(history), response(events, False)
        ]) as opened:
            clocks = {}
            self.assertEqual(games.fetch_current("basketball_ncaab", "test", clocks, deadline=time.monotonic()+80), events)
            self.assertTrue(clocks["complete"])
            self.assertLessEqual(clocks["captured_at"], clocks["observed_at"])
            self.assertEqual(props.fetch("nba", "test"), events)
            self.assertEqual(props.fetch_closing("nba", "game", "test"), history)
            self.assertEqual(props.fetch("nfl", "test"), events)
            for call in opened.call_args_list:
                req = call.args[0]
                self.assertEqual(req.get_header("Accept-encoding"), "gzip")
                self.assertEqual(req.get_header("X-api-key"), "test")
                self.assertNotIn("test", req.full_url)

    def test_short_throttle_and_transient_outage_retry(self):
        error = HTTPError("https://example.test", 503, "unavailable", {"Retry-After": "4"}, None)
        with patch.object(http.urllib.request, "urlopen", side_effect=[
            limited(3, "burst_limit_exceeded"), error, response([])
        ]), patch.object(http.time, "sleep") as sleep:
            self.assertEqual(games.fetch_current("football_nfl", "test", deadline=time.monotonic()+90), [])
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [3, 4])

    def test_daily_limit_during_enrichment_stops_before_the_next_event(self):
        with tempfile.TemporaryDirectory() as root, patch.object(http.urllib.request, "urlopen",
                side_effect=limited(9546)) as opened, patch.object(http.time, "sleep") as sleep:
            with self.assertRaisesRegex(http.QuotaDelay, "daily_bandwidth_exceeded"):
                props.build_sport("nba", [{"id": "a"}, {"id": "b"}], Path(root), "time", "test")
            self.assertEqual(opened.call_count, 1)
            sleep.assert_not_called()

    def test_history_only_cap_does_not_disable_live_odds(self):
        with patch.object(http.urllib.request, "urlopen", side_effect=[
            limited(9546, "history_event_limit"), response([{"id": "b"}])
        ]):
            self.assertIsNone(props.fetch_closing("nba", "a", "test"))
            self.assertEqual(props.fetch("nba", "test"), [{"id":"b"}])

    def test_compressed_history_cap_does_not_pause_the_odds_feed(self):
        with patch.object(http.urllib.request, "urlopen", side_effect=[
            limited(9546, "history_event_limit", compressed=True), response([{"id": "c"}])
        ]):
            self.assertIsNone(props.fetch_closing("nba", "a", "test"))
            self.assertEqual(games.fetch_current("basketball_nba", "test", deadline=time.monotonic()+80), [{"id": "c"}])

    def test_cold_start_or_permanent_error_is_not_silently_skipped(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
                "GITHUB_OUTPUT": root+"/outputs", "RUNNER_TEMP": root}):
            previous = Path(root)/"manifest.json"
            with self.assertRaisesRegex(RuntimeError, "without a previous"):
                http.run_publisher(Mock(side_effect=http.QuotaDelay("HTTP 429", 1900000000)), previous)
            previous.write_text("{}")
            denied = HTTPError("https://example.test", 401, "unauthorized", {}, None)
            with patch.object(http.urllib.request, "urlopen", side_effect=denied) as opened:
                with self.assertRaises(HTTPError):
                    http.run_publisher(lambda: props.fetch("nfl", "test"), previous)
                self.assertEqual(opened.call_count, 1)
            self.assertFalse((Path(root)/"outputs").exists())

    def test_both_publishers_honor_reset_and_do_not_republish_or_advance_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "GITHUB_OUTPUT": tmp+"/outputs", "RUNNER_TEMP": tmp, "GITHUB_STEP_SUMMARY": tmp+"/summary"
        }), patch.object(http.time, "time", return_value=1798752054) as now, redirect_stdout(io.StringIO()) as log:
            root = Path(tmp)
            previous = root/"previous.json"
            previous.write_text('{"generated_at":"unchanged"}')
            with patch.object(http.urllib.request, "urlopen", side_effect=limited(9546, "HTTP 429")) as opened:
                http.run_publisher(lambda: games.fetch_current("football_nfl", "test",
                                   deadline=time.monotonic()+480), previous)
                http.run_publisher(lambda: props.fetch("nba", "test"), previous)
                self.assertEqual(opened.call_count, 1)
            self.assertEqual((root/"outputs").read_text().splitlines(),
                             ["ready=false", "save_cooldown=true", "ready=false"])
            self.assertEqual(previous.read_text(), '{"generated_at":"unchanged"}')
            self.assertNotIn("private-account", (root/"summary").read_text()+log.getvalue())
            now.return_value += 9547
            build = Mock()
            http.run_publisher(build, previous)
            build.assert_called_once()
            self.assertTrue((root/"outputs").read_text().endswith("ready=true\n"))

"""Offline tests for input validation and preservation of the pregame archive."""

import gzip

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from build_inputs import enrich, publish, small, stored, load  # noqa: E402
from observations import join, nws  # noqa: E402
from validate import validate  # noqa: E402
from types import SimpleNamespace  # noqa: E402


def packet():
    slate = json.loads(gzip.decompress((ROOT / "tests/week17.json.gz").read_bytes()))
    return dict(
        schema="rtm.nfl.inputs.v1", slate=slate, history=[], generatedAt="2026-12-30T17:31:00Z", warnings=[]
    )


class Publisher(unittest.TestCase):
    def test_schema_and_pregame_archive(self):
        doc = packet()
        validate(doc)
        games = doc["slate"]["games"]
        self.assertEqual(len(games), 16)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            self.assertEqual(stored(path, 17), {r["id"]: small(r) for r in games})
            publish(path, doc)
            self.assertEqual(load(path / "latest.json"), doc)
            self.assertEqual(stored(path, 17), {r["id"]: r for r in games})
            bad = packet()
            bad["slate"]["games"][0]["home"]["score"] = 56
            with self.assertRaises(ValueError):
                publish(path, bad)
            self.assertEqual(load(path / "latest.json"), doc)
            self.assertEqual(load(path / "pregame-17.json"), doc["slate"])

    def test_cross_field_guardrails(self):
        for change in [
            lambda g: g.update(asOf=g["kickoff"]),
            lambda g: g.update(total=43),
            lambda g: g["home"].update(listedQb="unknown"),
            lambda g: g["home"]["roster"].append(g["away"]["roster"][0]),
            lambda g: g["home"]["roster"][0]["usage"].update(priorKey=202617),
            lambda g: g["home"]["updates"][0].update(at="2026-11-02T00:00:00Z"),
            lambda g: g["home"]["updates"][0].update(source="rotowire", status="START"),
            lambda g: g["weather"].update(at=g["kickoff"]),
        ]:
            doc = packet()
            change(doc["slate"]["games"][0])
            with self.assertRaises(ValueError):
                validate(doc)

    def test_supplement_confirms_existing_player_and_refuses_predictions(self):
        data = load(ROOT / "announcements-17.json")
        doc = packet()
        for g in doc["slate"]["games"]:
            for side in ("home", "away"):
                g[side]["updates"] = []
            enrich(g, data, [])
        self.assertEqual(
            sum(len(g[k]["updates"]) for g in doc["slate"]["games"] for k in ("home", "away")), 5
        )
        validate(doc)
        g = doc["slate"]["games"][0]
        event = dict(
            gameId=g["id"],
            team=g["home"]["team"],
            id=g["home"]["listedQb"],
            at=g["asOf"],
            source="rotowire",
            status="START",
        )
        with self.assertRaises(ValueError):
            enrich(g, {"updates": [event]}, [])
        event.update(id="unknown", source="league")
        with self.assertRaises(ValueError):
            enrich(g, {"updates": [event]}, [])

    def test_official_reports_require_an_unambiguous_match(self):
        g = packet()["slate"]["games"][0]
        side = g["home"]
        side["updates"] = []
        p = side["roster"][0]
        report = dict(
            name=p["name"],
            team=side["team"],
            position=p["position"],
            status="OUT",
            source="club",
            practice="DNP",
            at=g["asOf"],
            url="https://example.org/report",
        )
        errors = []
        rows = [report, dict(report, name="Unknown Player"), dict(report, at="2026-11-01T00:00:00Z")]
        join(g, dict(reports=rows, weather={}), errors)
        self.assertEqual(len(side["updates"]), 1)
        self.assertEqual(side["updates"][0]["id"], p["id"])
        self.assertEqual(len(errors), 1)

    def test_weather_normalization_offline(self):
        game = SimpleNamespace(home_team="CIN", kickoff=pd.Timestamp("2027-01-01T01:15Z"))
        forecast = {
            "startTime": "2027-01-01T02:00Z",
            "endTime": "2027-01-01T03:00Z",
            "temperatureUnit": "C",
            "temperature": -5,
            "windSpeed": "8 to 16 mph",
            "probabilityOfPrecipitation": {"value": 75},
        }
        pages = [
            {"properties": {"forecastHourly": "https://api.weather.gov/example"}},
            {"properties": {"periods": [forecast]}},
        ]
        with patch("observations.get", side_effect=[json.dumps(p).encode() for p in pages]):
            self.assertEqual(nws(game)["forecast"], {"tempF": 23, "windMph": 12, "precip": 0.75})
        with patch(
            "observations.get",
            return_value=b'{"properties":{"forecastHourly":"https://example.org/example"}}',
        ):
            with self.assertRaises(ValueError):
                nws(game)


if __name__ == "__main__":
    unittest.main()

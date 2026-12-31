"""Optional pregame injury-table and weather observations. Never retrieve predictions."""

from concurrent.futures import ThreadPoolExecutor
import re
import json
from urllib.request import Request, urlopen
from urllib.parse import urlparse
import pandas as pd
from lxml import html
from records import THROUGH, position
from official import CLUBS, OUTDOOR, COORDINATES, EXCLUDE, canonical, nfl_tables, team_tables


def get(url):
    req = Request(
        url, headers={"User-Agent": "RTM-NFL-inputs/1.0 (https://github.com/jdnhunter992/RTMPRO-Actions)"}
    )
    with urlopen(req, timeout=15) as response:
        return response.read(6000000)


def nws(g):
    lat, lon = COORDINATES[g.home_team]
    route = "https://api.weather.gov/points/" + str(lat) + "," + str(lon)
    hourly = json.loads(get(route))["properties"]["forecastHourly"]
    parsed = urlparse(hourly)
    if parsed.scheme != "https" or parsed.hostname != "api.weather.gov":
        raise ValueError("Unsupported weather URL")
    periods = json.loads(get(hourly))["properties"]["periods"]
    center = g.kickoff + pd.Timedelta(minutes=90)
    z = next(
        (r for r in periods if pd.Timestamp(r["startTime"]) <= center < pd.Timestamp(r["endTime"])), None
    )
    if not z:
        z = next(
            (r for r in periods if pd.Timestamp(r["startTime"]) <= g.kickoff < pd.Timestamp(r["endTime"])),
            None,
        )
    if not z:
        return None
    wind = [float(v) for v in re.findall(r"[\d.]+", z["windSpeed"])]
    mph = sum(wind) / len(wind) if wind else 0
    if "km" in z["windSpeed"].lower():
        mph /= 1.609344
    degrees = z["temperature"]
    if z.get("temperatureUnit") == "C":
        degrees = degrees * 1.8 + 32
    precip = z.get("probabilityOfPrecipitation", {}).get("value")
    f = {"tempF": degrees, "windMph": mph}
    if precip is not None:
        f["precip"] = float(precip) / 100
    return dict(at=pd.Timestamp.now(tz="UTC").isoformat(), forecast=f)


def get_reports(key, rows):
    week = int(rows[0].week)
    home = {g.home_team: g.away_team for g in rows}
    opp = {**home, **{v: k for k, v in home.items()}}
    league = key == "league"
    url = (
        "https://www.nfl.com/injuries/"
        if league
        else f"https://www.{CLUBS[key]}.com/team/injury-report/week/REG-{week}"
    )
    document = html.fromstring(get(url).decode("utf8", "replace"))
    seen = pd.Timestamp.now(tz="UTC").isoformat()
    if league:
        heading = " ".join(document.xpath('//h2[contains(@class,"roofline")]/text()'))
        if not re.search(rf"\bWEEK\s+{week}\b", heading, re.I):
            return []
        reports = {k: v for k, (other, v) in nfl_tables(document).items() if opp.get(k) == other}
    else:
        table = team_tables(document, week)
        if key not in table or opp[key] not in table:
            return []
        reports = {key: table[key]}
    facts = []
    for team, entries in reports.items():
        for name, pos, detail, practice, status in entries:
            if EXCLUDE.search(detail):
                continue
            code = status if status in ("OUT", "DOUBTFUL", "QUESTIONABLE") else practice
            if not code:
                continue
            facts.append(
                dict(
                    team=team,
                    name=name,
                    position=position(pos),
                    source="league" if league else "club",
                    at=seen,
                    status=code,
                    url=url,
                    practice={"FULL": "Full", "LIMITED": "Limited", "DNP": "DNP"}.get(practice, "Unknown"),
                )
            )
    return facts


def collect(schedule, official, weather):
    selected = schedule[(schedule.week > THROUGH) & ~schedule.final]
    rows = list(
        selected[
            (selected.week == selected.week.min()) & (selected.kickoff > pd.Timestamp.now(tz="UTC"))
        ].itertuples()
    )
    facts = {"reports": [], "weather": {}}
    issues = []
    if not rows:
        return facts, issues
    with ThreadPoolExecutor(6) as pool:
        jobs = []
        if official:
            keys = ["league"]
            if rows[0].week <= 18:
                # NYG serves a dynamic widget. Their standard weekly club URL returns 404.
                # NFL.com carries the same team's dated official practice report.
                keys.extend(t for g in rows for t in (g.home_team, g.away_team) if t != "NYG")
            for key in keys:
                jobs.append((key, "report", pool.submit(get_reports, key, rows)))
        if weather:
            for g in rows:
                if g.stadium_id in OUTDOOR and g.location == "Home" and g.home_team in COORDINATES:
                    jobs.append((g.game_id, "weather", pool.submit(nws, g)))
        for key, kind, job in jobs:
            try:
                result = job.result()
                if kind == "report":
                    facts["reports"].extend(result)
                elif result:
                    facts["weather"][key] = result
                else:
                    issues.append(f"{key} has no hourly forecast for kickoff")
            except Exception as exc:
                issues.append(f"{key} {kind} unavailable ({type(exc).__name__})")
    if official and "NYG" in {t for g in rows for t in (g.home_team, g.away_team)}:
        if not any(r["team"] == "NYG" for r in facts["reports"]):
            issues.append("NYG has no matching league updates. Check the app injury report.")
    if official and not facts["reports"]:
        issues.append(
            "No currently matched club or NFL injury tables. Use league data or dated manual updates."
        )
    return facts, issues


def join(game, facts, warnings):
    if game["id"] in facts["weather"]:
        game["weather"] = facts["weather"][game["id"]]
    for k in ["home", "away"]:
        side = game[k]
        rows = [r for r in facts["reports"] if r["team"] == side["team"]]
        missed = set()
        for r in rows:
            if pd.Timestamp(r["at"]) < pd.Timestamp(game["kickoff"]) - pd.Timedelta(days=8):
                continue
            matches = [
                p
                for p in side["roster"]
                if canonical(r["name"])
                and canonical(r["name"]) in {canonical(p.get("name")), canonical(p.get("alternateName"))}
            ]
            if len(matches) > 1:
                matches = [p for p in matches if p["position"] == r["position"]]
            if len(matches) != 1 or ((r.get("position") == "QB") != (matches[0]["position"] == "QB")):
                missed.add(r["name"])
                continue
            record = {key: r[key] for key in ("source", "status", "practice", "at", "url")}
            side["updates"].append(dict(id=matches[0]["id"], **record))
        if missed:
            warnings.append(
                f"{side['team']} skipped {len(missed)} official names without a unique roster match"
            )

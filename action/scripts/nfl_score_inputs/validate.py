"""Reject malformed observations and incomplete history before replacing a working feed."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from jsonschema import Draft202012Validator

HERE = Path(__file__).resolve().parent
SCHEMA = json.loads((HERE / "inputs.schema.json").read_text(encoding="utf8"))
CHECK = Draft202012Validator(SCHEMA)
CHECKPOINT = datetime.fromisoformat("2026-12-30T15:35:18.188747Z")
COUNTS = {17: 16, 18: 16, 19: 6, 20: 4, 21: 2, 22: 1}
TYPES = {17: "REG", 18: "REG", 19: "WC", 20: "DIV", 21: "CON", 22: "SB"}
ALIASES = dict(
    LAR="LA",
    WSH="WAS",
    WSF="WAS",
    WFT="WAS",
    WDC="WAS",
    ARZ="ARI",
    JAC="JAX",
    OAK="LV",
    SD="LAC",
    STL="LA",
    BLT="BAL",
    CLV="CLE",
    GNB="GB",
    KAN="KC",
    SFO="SF",
    TAM="TB",
)


def team(t):
    return ALIASES.get(t, t)


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def time(value):
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo is not None, "Expected timestamp with timezone")
    return dt.astimezone(timezone.utc)


def validate_slate(slate, week, earliest, latest, complete=False):
    require(slate["week"] == week, "Missing or out of order historical weeks")
    games = slate["games"]
    require(len(set(g["id"] for g in games)) == len(games), "Duplicate game ID")
    pairs = [(team(g["home"]["team"]), team(g["away"]["team"])) for g in games]
    schedule = [tuple(map(team, p)) for p in slate.get("schedule", pairs)]
    require(len(set(t for p in schedule for t in p)) == len(schedule) * 2, "Duplicate team")
    require(set(pairs) <= set(schedule) and len(set(pairs)) == len(pairs), "Invalid slate schedule")
    if complete:
        require(len(pairs) == len(schedule) == COUNTS[week], "Incomplete historical week")
    for g in games:
        gid = g["id"]
        require(g["type"] == TYPES[week], "Wrong season phase for " + gid)
        start = time(g["kickoff"])
        cut = time(g["asOf"])
        require(earliest <= cut < start and cut <= latest, "Pregame cutoff out of order for " + gid)
        if "weather" in g:
            require(time(g["weather"]["at"]) <= cut, "Future weather for " + gid)
        seen = set()
        for key in ("home", "away"):
            side = g[key]
            roster = side["roster"]
            ids = {p["id"] for p in roster}
            qbs = {p["id"] for p in roster if p["position"] == "QB"}
            require(len(ids) == len(roster) and not ids.intersection(seen), "Duplicate player in " + gid)
            seen.update(ids)
            require(
                set(side.get("baseDepth", [])) <= qbs and side.get("listedQb") in qbs | {None},
                "QB missing from roster for " + gid,
            )
            if any("rank" in p for p in roster):
                require("depthAt" in side, "Missing depth timestamp")
            if "depthAt" in side:
                require(time(side["depthAt"]) <= cut, "Future depth in " + gid)
            for p in roster:
                for label in ("report", "blocked"):
                    if label not in p:
                        continue
                    v = p[label]
                    require(time(v["at"]) <= cut, "Future player report for " + p["id"])
                    if label == "report" and v["status"] not in ("IR", "PUP"):
                        require(side.get("reportsKnown", True), "Reports present on a team marked missing")
                usage = p.get("usage", {})
                require(usage.get("priorKey", 0) < 202600 + week, "Future player stats for " + p["id"])
            for row in side.get("updates", []):
                require(row["id"] in ids, "Unknown player in " + gid)
                at = time(row["at"])
                posted = time(row.get("posted", row["at"]))
                require(
                    start - timedelta(days=8) <= posted <= at <= cut,
                    "Stale or future update for " + row["id"],
                )


def validate(packet):
    error = next(CHECK.iter_errors(packet), None)
    if error is not None:
        raise ValueError(f"{error.json_path} {error.message[:200]}")
    now = time(packet["generatedAt"])
    week = 17
    through = CHECKPOINT
    for batch in packet.get("history", []):
        previous = batch["pregame"]
        validate_slate(previous, week, through, now, complete=True)
        results = batch["finals"]
        a = time(results["completedAt"])
        require(results["week"] == week and through < a <= now, "Invalid completed week")
        games = {g["id"]: g for g in previous["games"]}
        require(
            len(results["games"]) == len(games) == len(set(g["id"] for g in results["games"])),
            "Missing or duplicate game results",
        )
        for g in results["games"]:
            original = games.get(g["id"])
            require(original and time(original["kickoff"]) < a, "Incomplete game " + g["id"])
            require(
                (g.get("closingTotal") is None) == (g.get("closingHomeMargin") is None),
                "Incomplete historical prices",
            )
            for key in ["home", "away"]:
                side = g[key]
                require(team(side["team"]) == team(original[key]["team"]), "Historical team mismatch")
                require(len({p["id"] for p in side["passers"]}) == len(side["passers"]), "Duplicate passer")
        through = a
        week += 1
    validate_slate(packet["slate"], week, through, now)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    opts = parser.parse_args()
    validate(json.loads(opts.file.read_text(encoding="utf8")))
    print("Valid RTM NFL scoring inputs")

"""Live Juice Reel page collector for the Sharp Tracker dataset.

Only public schedule, full-game analysis, and filtered graph API responses are
requested. No browser, login, private account data, or bypass logic is used.
The collector stops immediately on 401/403/429 or a challenge page.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import json
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

BASE_URL = "https://www.juicereel.com"
RTM_INDEX_URL = "https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/propline-game-odds-data/game-odds/{sport}/index.json"
LEAGUES = {"nfl": "nfl", "cfb": "ncaaf", "ncaab": "ncaab", "nhl": "nhl", "mlb": "mlb", "wnba": "wnba", "nba": "nba"}
MARKET_ALIASES = {
    "moneyline": "moneyline", "money-line": "moneyline", "h2h": "moneyline",
    "spread": "spread", "point-spread": "spread", "puck-line": "spread", "spreads": "spread",
    "total": "total", "totals": "total", "over-under": "total",
    "total-points": "total", "total-goals": "total",
}

# Mascot suffixes are stripped only as an additional exact alias. They are not
# used for fuzzy or prefix-based matching.
MASCOT_SUFFIXES = tuple(sorted({
    "Aggies", "Antelopes", "Aztecs", "Badgers", "Bearcats", "Bears", "Beavers", "Bison",
    "Black Bears", "Blue Devils", "Blue Hens", "Fightin Blue Hens", "Fighting Blue Hens",
    "Blue Hose", "Blue Raiders", "Blazers", "Bobcats", "Bulldogs", "Golden Panthers",
    "Boilermakers", "Broncos", "Bruins", "Bulls", "Buccaneers", "Cardinal", "Cardinals",
    "Catamounts", "Cavaliers", "Chanticleers", "Chippewas", "Colonels", "Commodores", "Cougars",
    "Cowboys", "Crimson Tide", "Cyclones", "Delta Devils", "Demons", "Demon Deacons", "Dukes",
    "Ducks", "Eagles", "Explorers", "Falcons", "Flames", "Flyers", "Fighting Camels",
    "Fighting Illini", "Fighting Irish", "Gamecocks", "Gators", "Gaels", "Golden Bears",
    "Golden Eagles", "Golden Flashes", "Golden Gophers", "Golden Hurricane", "Golden Lions",
    "Governors", "Green Wave", "Hawkeyes", "Hokies", "Hoosiers", "Horned Frogs", "Hurricanes",
    "Huskies", "Jaguars", "Jayhawks", "Keydets", "Knights", "Leathernecks", "Lions", "Lobos",
    "Longhorns", "Lumberjacks", "Mean Green", "Midshipmen", "Miners", "Minutemen", "Monarchs",
    "Mountaineers", "Musketeers", "Mustangs", "Nittany Lions", "Orange", "Owls", "Panthers",
    "Penguins", "Phoenix", "Pirates", "Ragin Cajuns", "Rainbow Warriors", "Rams", "Razorbacks",
    "Rebels", "Red Raiders", "RedHawks", "Red Wolves", "Roadrunners", "Rockets", "Salukis",
    "Scarlet Knights", "Seahawks", "Seminoles", "Sharks", "Sooners", "Spartans", "Sun Devils",
    "Tar Heels", "Terrapins", "Thundering Herd", "Tigers", "Tribe", "Trojans", "Utes", "Vaqueros",
    "Vikings", "Volunteers", "Warhawks", "Wildcats", "Wolf Pack", "Wolfpack", "Wolverines",
    "Yellow Jackets", "Zips", "Red Storm", "Golden Rams", "Pride", "Hoyas", "Mocs", "49ers",
    "Runnin Utes", "Runnin Rebels",
}))
TEAM_ALIASES = {
    "app state": ("appalachian state",), "appalachian state": ("app state",),
    "central florida": ("ucf",), "ucf": ("central florida",),
    "ole miss": ("mississippi",), "mississippi": ("ole miss",),
    "uconn": ("connecticut",), "connecticut": ("uconn",),
    "cal": ("california",), "california": ("cal",),
    "nc state": ("north carolina state",), "north carolina state": ("nc state",),
    "miami ohio": ("miami oh",), "miami oh": ("miami ohio",),
    "texas am corpus christi": ("texas am cc", "amcc"),
    "texas am cc": ("texas am corpus christi", "amcc"),
    "illinois chicago": ("uic",), "uic": ("illinois chicago",),
    "southern california": ("usc",),
    "miami fl": ("miami",), "miami florida": ("miami",),
    "liu brooklyn": ("liu", "long island", "long island university"),
}
NCAAB_TEAM_ALIAS_OVERRIDES = {
    "arkansas lr": "little rock", "arkansas little rock": "little rock", "ualr": "little rock",
    "uncg": "unc greensboro", "unc greensboro spartans": "unc greensboro",
    "uncw": "unc wilmington", "unc wilmington": "unc wilmington",
    "nc state": "nc state", "nc st": "nc state", "ncsu": "nc state",
    "georgia st": "georgia state", "florida st": "florida state", "south carolina st": "south carolina state",
    "jacksonville st": "jacksonville state", "middle tenn state": "mtsu",
    "iu indy": "iu indy", "iupui": "iu indy",
    "umass lowell": "umass lowell", "mass lowell": "umass lowell",
    "massachusetts lowell": "umass lowell",
    "stephen austin": "stephen f austin", "university at albany": "ualb", "albany": "ualb",
    "army west point": "army", "miami fl": "miami", "miami florida": "miami",
    "new orleans": "lsu new orleans", "tennessee martin": "ut martin",
    "long island": "liu", "long island university": "liu", "liu": "liu",
    "detroit": "detroit mercy", "queens nc": "queens university",
    "louisiana lafayette": "louisiana", "hawaii": "hawaii",
    "cal state northridge": "california state northridge", "csun": "california state northridge",
}

try:
    NCAAB_TEAM_DIRECTORY = json.loads(Path(__file__).with_name("ncaab_team_aliases.json").read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError):
    NCAAB_TEAM_DIRECTORY = {"teams": []}


class AccessRestricted(RuntimeError):
    pass


class RequestBudgetExceeded(RuntimeError):
    pass


class RequestBudget:
    def __init__(self, maximum: int):
        self.maximum = maximum
        self.used = 0
        self._lock = threading.Lock()

    def reserve(self) -> None:
        with self._lock:
            if self.used >= self.maximum:
                raise RequestBudgetExceeded(f"request budget reached ({self.maximum})")
            self.used += 1


class PageParser(HTMLParser):
    """Capture only schedule-card, market-split, and money-table facts."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors: list[dict[str, Any]] = []
        self.anchor_stack: list[dict[str, Any]] = []
        self.section_stack: list[str | None] = []
        self.section_text: dict[str, list[str]] = {}
        self.section_images: dict[str, dict[str, dict[str, Any]]] = {}
        self.section_rows: dict[str, list[list[str]]] = {}
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._image_stack: list[tuple[str | None, str | None]] = []

    @property
    def section(self) -> str | None:
        return self.section_stack[-1] if self.section_stack else None

    @property
    def image(self) -> tuple[str | None, str | None]:
        return self._image_stack[-1] if self._image_stack else (None, None)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {key: value for key, value in attrs}
        if tag == "section":
            section_id = a.get("aria-labelledby")
            self.section_stack.append(section_id)
            if section_id:
                self.section_text.setdefault(section_id, [])
                self.section_images.setdefault(section_id, {})
                self.section_rows.setdefault(section_id, [])
        if tag == "a":
            anchor = {"href": a.get("href"), "data_date": a.get("data-date"), "titles": [], "times": [], "text": []}
            self.anchor_stack.append(anchor)
        if self.anchor_stack:
            if tag == "span" and a.get("title"):
                self.anchor_stack[-1]["titles"].append(a["title"])
            if tag == "time" and a.get("datetime"):
                self.anchor_stack[-1]["times"].append(a["datetime"])
        if tag == "tr" and self.section == "money-title":
            self._row = []
        if tag in ("th", "td") and self._row is not None:
            self._cell = []
        if a.get("role") == "img" and a.get("aria-label") and self.section:
            label = a["aria-label"]
            self.section_images[self.section].setdefault(label, {"widths": []})
            self._image_stack.append((self.section, label))
        elif self.image[1] and tag in ("span", "div") and a.get("style"):
            match = re.search(r"(?:^|;)\s*width\s*:\s*([0-9.]+)%", a["style"], re.I)
            if match:
                sec, label = self.image
                self.section_images[sec][label]["widths"].append(float(match.group(1)))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td") and self._cell is not None and self._row is not None:
            self._row.append(" ".join(self._cell).strip())
            self._cell = None
        if tag == "tr" and self._row is not None:
            if self.section:
                self.section_rows.setdefault(self.section, []).append(self._row)
            self._row = None
        if tag == "a" and self.anchor_stack:
            self.anchors.append(self.anchor_stack.pop())
        if tag == "section" and self.section_stack:
            self.section_stack.pop()
        if tag in ("div", "span") and self._image_stack:
            # Closing nested spans/divs must not pop the active role=img until
            # its actual element closes; tracked by the stack's matching depth.
            pass
        if tag == "div" and self._image_stack:
            # role=img is a div in the observed source markup. Its bar spans are
            # the only widths captured within that active image.
            self._image_stack.pop()

    def handle_data(self, data: str) -> None:
        value = data.strip()
        if not value:
            return
        if self.section:
            self.section_text.setdefault(self.section, []).append(value)
        if self.anchor_stack:
            self.anchor_stack[-1]["text"].append(value)
        if self._cell is not None:
            self._cell.append(value)
        elif self._row is not None:
            self._row.append(value)


def parse_page(html: str) -> PageParser:
    parser = PageParser()
    parser.feed(html)
    parser.close()
    return parser


def normalize_team(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.lower().replace("&", " and ").replace("’", "'").replace("'", "")
    text = re.sub(r"\bsaint\b", "st", text)
    text = re.sub(r"\bst\.?\b", "st", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def ncaab_alias_variants(value: Any) -> set[str]:
    key = normalize_team(value)
    if not key:
        return set()
    variants = {key}
    variants.add(re.sub(r"^(?:the|university at)\s+", "", key))
    variants.update(re.sub(r"\bstate\b", "st", item) for item in tuple(variants))
    variants.update(re.sub(r"\bst\b", "state", item) for item in tuple(variants))
    return {item for item in variants if item}


def build_ncaab_team_alias_index() -> tuple[dict[str, str], set[str]]:
    index: dict[str, str] = {}
    ambiguous: set[str] = set()

    def add(alias: Any, team_id: str) -> None:
        for key in ncaab_alias_variants(alias):
            if key in ambiguous:
                continue
            prior = index.get(key)
            if prior and prior != team_id:
                index.pop(key, None)
                ambiguous.add(key)
            else:
                index[key] = team_id

    mascots: set[str] = set()
    for team in NCAAB_TEAM_DIRECTORY.get("teams", []):
        team_id = str(team.get("id") or "").strip()
        if not team_id:
            continue
        for alias in team.get("aliases", []):
            add(alias, team_id)
        mascot = str(team.get("mascot") or "").strip()
        if mascot:
            mascots.add(mascot)

    for alias, target in NCAAB_TEAM_ALIAS_OVERRIDES.items():
        target_id = next((index[key] for key in ncaab_alias_variants(target) if key in index), None)
        if target_id:
            add(alias, target_id)
    return index, mascots


NCAAB_TEAM_ID_BY_ALIAS, NCAAB_MASCOT_SUFFIXES = build_ncaab_team_alias_index()


def team_keys(value: Any, aliases: Iterable[Any] = (), sport: str = "") -> set[str]:
    keys: set[str] = set()
    mascot_suffixes = (*MASCOT_SUFFIXES, *NCAAB_MASCOT_SUFFIXES) if sport == "ncaab" else MASCOT_SUFFIXES
    pending = [normalize_team(item) for item in (value, *aliases)]
    visited: set[str] = set()
    while pending:
        name = pending.pop()
        if not name or name in visited:
            continue
        visited.add(name)
        keys.add(name)

        variants = {name, re.sub(r"\bstate\b", "st", name), re.sub(r"\bst\b", "state", name)}
        if sport == "ncaab":
            variants.update(ncaab_alias_variants(name))
        pending.extend(variant for variant in variants if variant and variant not in visited)
        pending.extend(normalize_team(alias) for alias in TEAM_ALIASES.get(name, ()))

        for suffix in mascot_suffixes:
            suffix_key = normalize_team(suffix)
            if name.endswith(" " + suffix_key):
                base = name[: -(len(suffix_key) + 1)].strip()
                if base and base not in visited:
                    pending.append(base)

        if sport == "ncaab":
            for variant in variants:
                team_id = NCAAB_TEAM_ID_BY_ALIAS.get(variant)
                if team_id:
                    keys.add(f"ncaab:{team_id}")
            alias_target = NCAAB_TEAM_ALIAS_OVERRIDES.get(name)
            if alias_target:
                pending.append(normalize_team(alias_target))
    return keys


def aliases_for_app(event: dict, side: str) -> list[Any]:
    values: list[Any] = []
    aliases = event.get("team_aliases") or event.get("aliases") or {}
    if isinstance(aliases, dict):
        side_values = aliases.get(side) or aliases.get(f"{side}_team") or []
        values.extend(side_values if isinstance(side_values, list) else [side_values])
    side_values = event.get(f"{side}_aliases") or []
    values.extend(side_values if isinstance(side_values, list) else [side_values])
    abbr = event.get(f"{side}_abbr") or event.get(f"{side}Abbr")
    if abbr:
        values.append(abbr)
    return values


def same_teams(app_event: dict, source_event: dict) -> tuple[bool, bool]:
    sport = event_sport(app_event) or event_sport(source_event)
    app_home = team_keys(app_event.get("home_team") or app_event.get("home"), aliases_for_app(app_event, "home"), sport)
    app_away = team_keys(app_event.get("away_team") or app_event.get("away"), aliases_for_app(app_event, "away"), sport)
    source_home = team_keys(source_event.get("home_team"), sport=sport)
    source_away = team_keys(source_event.get("away_team"), sport=sport)
    if app_home & source_home and app_away & source_away:
        return True, False
    if app_home & source_away and app_away & source_home:
        return True, True
    return False, False


def get_event_time(event: dict) -> datetime | None:
    value = event.get("commence_time") or event.get("start_time") or event.get("scheduled_start_utc") or event.get("date")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def event_sport(event: dict) -> str:
    value = str(event.get("sport") or event.get("league") or "").lower()
    if value in LEAGUES:
        return value
    return next((sport for sport, league in LEAGUES.items() if value == league), "")


def event_key(event: dict) -> str:
    return str(event.get("event_id") or event.get("id") or "")


def app_key(event: dict) -> str:
    return f"{event_sport(event)}:{event_key(event)}"


def event_is_in_window(event: dict, now: datetime) -> bool:
    status = str(event.get("status") or "").lower()
    if any(word in status for word in ("final", "complete", "completed", "closed")):
        return False
    start = get_event_time(event)
    if not start:
        return True
    if start < now and not any(word in status for word in ("live", "in progress", "in_progress", "in-progress")):
        return False
    sport = event_sport(event)
    horizon_days = 7 if sport in {"nfl", "cfb"} else 2
    return start <= now + timedelta(days=horizon_days)


def request_html(url: str, budget: RequestBudget, stop_event: threading.Event,
                 etag: str | None = None, last_modified: str | None = None,
                 accept: str = "text/html,application/xhtml+xml") -> tuple[str | None, dict[str, str], int]:
    headers = {
        "User-Agent": "SharpTrackerPublisher/1.0 (authorized public market data collection)",
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.8",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    for attempt in range(3):
        if stop_event.is_set():
            raise AccessRestricted("collection stopped after a source access restriction")
        budget.reserve()
        request = Request(url, headers=headers)
        try:
            with urlopen(request, timeout=18) as response:
                response_headers = {key.lower(): value for key, value in response.headers.items()}
                html = response.read(3_000_001).decode("utf-8", "replace")
                if len(html) > 3_000_000:
                    raise ValueError(f"response exceeded 3 MB: {url}")
                if looks_restricted(html):
                    stop_event.set()
                    raise AccessRestricted(f"source returned an access challenge for {url}")
                return html, response_headers, response.status
        except HTTPError as exc:
            if exc.code == 304:
                return None, {key.lower(): value for key, value in exc.headers.items()}, 304
            if exc.code in (401, 403, 429):
                stop_event.set()
                raise AccessRestricted(f"source returned HTTP {exc.code} for {url}") from exc
            if exc.code == 404:
                return "", {key.lower(): value for key, value in exc.headers.items()}, 404
            if exc.code >= 500 and attempt < 2:
                time.sleep(retry_wait(attempt, exc.headers.get("Retry-After")))
                continue
            raise RuntimeError(f"HTTP {exc.code} for {url}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            if attempt < 2:
                time.sleep(min(8, 2 ** attempt))
                continue
            raise RuntimeError(f"request failed for {url}: {exc}") from exc
    raise RuntimeError(f"request failed for {url}")


def extract_initial_sharp(html: str) -> dict | None:
    """Read Juice Reel's public, server-rendered sharp graph payload."""
    for match in re.finditer(r"<script[^>]*>(.*?)</script\s*>", html, re.I | re.S):
        script = match.group(1)
        # Next.js streams script chunks as JSON string literals. Decode those
        # strings first so embedded object boundaries are unambiguous.
        chunks = [script]
        for literal in re.findall(r"self\.__next_f\.push\(\[\s*\d+\s*,\s*(\"(?:\\.|[^\"])*\")\s*\]\)", script):
            try:
                chunks.append(json.loads(literal))
            except json.JSONDecodeError:
                continue
        for chunk in chunks:
            marker = re.search(r'["\\]initialSharp["\\]\s*:', chunk)
            if not marker:
                continue
            start = chunk.find("{", marker.end())
            if start < 0:
                continue
            try:
                value, _ = json.JSONDecoder().raw_decode(chunk[start:])
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict) and isinstance(value.get("chartPoints"), list):
                return value
    return None


def normalize_graph_dataset(raw: dict, fetched_at: str) -> dict:
    points = []
    for point in raw.get("chartPoints", []) if isinstance(raw.get("chartPoints"), list) else []:
        if not isinstance(point, dict):
            continue
        meta = point.get("meta") if isinstance(point.get("meta"), dict) else {}
        x, y = point.get("x"), point.get("y")
        try:
            percentile = float(x) * 100 if x is not None else None
        except (TypeError, ValueError):
            percentile = None
        try:
            average_units = float(y) if y is not None else None
        except (TypeError, ValueError):
            average_units = None
        points.append({
            "percentile": percentile,
            "average_units_risked": average_units,
            "label": point.get("yString"),
            "home_bets": meta.get("homeTeamBets"),
            "away_bets": meta.get("awayTeamBets"),
            "other_bets": meta.get("otherPositionBets"),
            "home_units_risked": meta.get("totalHomeUnits"),
            "away_units_risked": meta.get("totalAwayUnits"),
            "other_units_risked": meta.get("totalOtherUnits"),
            "most_bets_side": meta.get("mostBetsFieldName"),
            "source_x": x,
            "source_y": y,
            "source_meta": meta,
        })
    return {
        "fetched_at": fetched_at,
        "chart_points": points,
        "bet_meta": raw.get("betMeta") if isinstance(raw.get("betMeta"), dict) else {},
        "event_meta": raw.get("eventMeta") if isinstance(raw.get("eventMeta"), dict) else {},
        "source": {key: raw.get(key) for key in ("eventId", "betKey") if raw.get(key) is not None},
    }


def option_value(option: Any) -> Any:
    if not isinstance(option, dict):
        return option
    for key in ("value", "betValue", "line", "name", "label"):
        if option.get(key) is not None:
            return option[key]
    return None


def option_key(value: Any) -> str:
    return str(value).strip()


def retry_wait(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            return min(120.0, max(0.0, float(retry_after)))
        except (TypeError, ValueError):
            try:
                when = parsedate_to_datetime(retry_after)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                return min(120.0, max(0.0, (when.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                pass
    return min(60.0, float(2 ** max(0, min(int(attempt), 6))))


def looks_restricted(html: str) -> bool:
    head = html[:50000].lower()
    return any(term in head for term in ("cf-chl-", "captcha", "verify you are human", "access denied", "automated requests"))


def fetch_json(url: str, budget: RequestBudget) -> Any:
    budget.reserve()
    request = Request(url, headers={"User-Agent": "SharpTrackerPublisher/1.0", "Accept": "application/json"})
    with urlopen(request, timeout=18) as response:
        return json.loads(response.read().decode("utf-8"))


def parse_schedule(html: str, league: str) -> list[dict]:
    parser = parse_page(html)
    prefix = f"/leagues/{league}/"
    events: list[dict] = []
    seen = set()
    for anchor in parser.anchors:
        href = anchor.get("href") or ""
        path = urlparse(href).path
        if not path.startswith(prefix) or "/team/" in path or "/analysis/" in path or "/markets/" in path:
            continue
        route = re.match(rf"^/leagues/{re.escape(league)}/\d{{4}}-\d{{2}}-\d{{2}}/.+", path)
        if not route or path in seen:
            continue
        titles = list(dict.fromkeys(t.strip() for t in anchor.get("titles", []) if t and t.strip()))
        if len(titles) < 2:
            continue
        start = next(iter(anchor.get("times", [])), None)
        source_url = urljoin(BASE_URL, href)
        if urlparse(source_url).hostname != "www.juicereel.com":
            continue
        events.append({
            "event_id": path,
            "source_event_id": path,
            "sport": next((sport for sport, value in LEAGUES.items() if value == league), ""),
            "league": league,
            "home_team": titles[0],
            "away_team": titles[1],
            "commence_time": start,
            "source_url": source_url,
        })
        seen.add(path)
    return events


def parse_market_links(html: str, event_url: str) -> dict[str, str]:
    parser = parse_page(html)
    candidates: dict[str, tuple[int, str]] = {}
    for anchor in parser.anchors:
        href = anchor.get("href") or ""
        path = urlparse(href).path
        match = re.search(r"/(analysis|markets)/([^/?#]+)", path)
        if not match:
            continue
        route_type, slug = match.groups()
        market = MARKET_ALIASES.get(slug.lower())
        source_url = urljoin(event_url, href)
        if not market or urlparse(source_url).hostname != "www.juicereel.com":
            continue

        # `/markets/...` pages are sportsbook odds comparison pages. SharpMush
        # splits and bettor percentile graphs live on `/analysis/...` pages.
        # Event pages often list the odds URL first, then expose the analysis
        # URL only from the default market page, so always prefer analysis when
        # both routes are present for the same market.
        priority = 2 if route_type == "analysis" else 1
        current = candidates.get(market)
        if current is None or priority > current[0]:
            candidates[market] = (priority, source_url)
    return {market: url for market, (_, url) in candidates.items()}


def needs_analysis_navigation(links: dict[str, str]) -> bool:
    """Whether the event page needs a follow-up to discover analysis links."""
    if len(links) < 3:
        return bool(links)
    return any("/markets/" in urlparse(url).path for url in links.values())


def _number(value: str) -> float | None:
    try:
        return float(value.replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def parse_pair(label: str, widths: list[float]) -> dict[str, float]:
    match = re.search(r":\s*(.*?)\s+([0-9]+(?:\.[0-9]+)?)%\s*,\s*(.*?)\s+([0-9]+(?:\.[0-9]+)?)%\s*$", label)
    if not match:
        return {}
    first = widths[0] if len(widths) > 0 else _number(match.group(2))
    second = widths[1] if len(widths) > 1 else _number(match.group(4))
    if first is None or second is None:
        return {}
    return {match.group(1).strip(): first, match.group(3).strip(): second}


def selection_key(label: str, first_team: str, second_team: str, market: str) -> str | None:
    value = normalize_team(label)
    if market == "total":
        if value in ("over", "o"):
            return "over"
        if value in ("under", "u"):
            return "under"
        return None
    if team_keys(first_team) & team_keys(label):
        return "home"
    if team_keys(second_team) & team_keys(label):
        return "away"
    return None


def graph_payload(sharp: dict | None, first_team: str, second_team: str, fetched_at: str) -> dict | None:
    if not sharp:
        return None
    graph_event_id = sharp.get("eventId")
    try:
        graph_event_id = int(graph_event_id)
    except (TypeError, ValueError):
        graph_event_id = str(graph_event_id) if graph_event_id is not None else None
    return {
        "schema_version": 1,
        "source_event_id": graph_event_id,
        "bet_key": sharp.get("betKey"),
        "source_home_team": first_team,
        "source_away_team": second_team,
        "bet_value_options": sharp.get("betValueOptions") if isinstance(sharp.get("betValueOptions"), list) else [],
        "all": normalize_graph_dataset(sharp, fetched_at),
        "by_bet_value": {},
    }


def parse_market_page(html: str, market: str, first_team: str, second_team: str,
                      source_url: str, fetched_at: str, etag: str | None = None,
                      last_modified: str | None = None) -> dict:
    parser = parse_page(html)
    graph = graph_payload(extract_initial_sharp(html), first_team, second_team, fetched_at)
    if "splits-title" not in parser.section_text:
        result = {"status": "insufficient_data", "source_url": source_url,
                  "fetched_at": fetched_at, "graph_checked_at": fetched_at}
        if graph:
            result["graph"] = graph
        if etag:
            result["source_etag"] = etag
        if last_modified:
            result["source_last_modified"] = last_modified
        return result
    images = {**parser.section_images.get("splits-title", {}), **parser.section_images.get("sharpmush-title", {})}
    texts = {name: " ".join(values) for name, values in parser.section_text.items()}
    pairs: dict[str, dict[str, float]] = {}
    for label, data in images.items():
        if label.startswith(("Share of bets:", "Share of money:", "Best-ranked group:", "Worst-ranked group:")):
            pairs[label.split(":", 1)[0]] = parse_pair(label, data.get("widths", []))

    sides = ("over", "under") if market == "total" else ("home", "away")
    fields: dict[str, dict[str, float | None]] = {side: {"sharp_pct": None, "mush_pct": None, "public_bet_pct": None, "money_pct": None, "money_risked": None} for side in sides}
    display_names = {"home": first_team, "away": second_team, "over": "Over", "under": "Under"}
    for pair_type, target in (("Share of bets", "public_bet_pct"), ("Share of money", "money_pct"), ("Best-ranked group", "sharp_pct"), ("Worst-ranked group", "mush_pct")):
        for label, value in pairs.get(pair_type, {}).items():
            side = selection_key(label, first_team, second_team, market)
            if side in fields:
                fields[side][target] = value

    total_bets = None
    match = re.search(r"([0-9][0-9,]*)\s+tracked bets on\b", texts.get("splits-title", ""), re.I)
    if match:
        total_bets = int(match.group(1).replace(",", ""))
    counts: dict[str, int | None] = {"sharp": None, "mush": None}
    for group, key in (("Best-ranked group", "sharp"), ("Worst-ranked group", "mush")):
        match = re.search(rf"{re.escape(group)}\s*[·•]\s*([0-9][0-9,]*)\s+bets", texts.get("sharpmush-title", ""), re.I)
        if match:
            counts[key] = int(match.group(1).replace(",", ""))

    total_money = None
    match = re.search(r"On this market:\s*\$\s*([0-9][0-9,]*(?:\.\d+)?)", texts.get("money-title", ""), re.I)
    if match:
        total_money = _number(match.group(1))
    rows = parser.section_rows.get("money-title", [])
    for row in rows:
        if len(row) < 2 or normalize_team(row[0]) in ("side", ""):
            continue
        side = selection_key(row[0], first_team, second_team, market)
        if side in fields:
            fields[side]["money_risked"] = _number(row[1])
            if len(row) > 2:
                # Total bets are market-level; selection-specific counts are not
                # part of the stable consumer contract yet.
                pass

    graph_points = graph.get("all", {}).get("chart_points", []) if isinstance(graph, dict) else []
    has_other_bets = any(
        (_number(str(point.get("other_bets") or "")) or 0) > 0
        or (_number(str(point.get("other_units_risked") or "")) or 0) > 0
        for point in graph_points if isinstance(point, dict)
    )

    diff_label = next((label for label in images if label.startswith("SharpMush difference:")), "")
    source_diff = None
    favored = None
    match = re.search(r"SharpMush difference:\s*([+-]?[0-9]+(?:\.[0-9]+)?)\s*pp(?:;\s*(.+?))?$", diff_label)
    if match:
        source_diff = _number(match.group(1))
        selection = selection_key(match.group(2) or "", first_team, second_team, market)
        favored = selection

    if market == "spread":
        # The observed analysis page exposes market-wide splits but no stable
        # line identifier. Keep lines null instead of attaching an unverified line.
        market_lines = {"home_line": None, "away_line": None, "market_scope": "market_level"}
    elif market == "total":
        market_lines = {"line": None, "market_scope": "market_level"}
    else:
        market_lines = {"market_scope": "market_level"}
    available = all(fields[side]["sharp_pct"] is not None and fields[side]["mush_pct"] is not None for side in sides)
    validation_errors = []
    for field in ("sharp_pct", "mush_pct", "public_bet_pct", "money_pct"):
        values = [fields[side][field] for side in sides]
        if all(value is not None for value in values) and abs(sum(values) - 100) > 3.5 and not has_other_bets:
            validation_errors.append(f"{field}: two-sided source percentages sum to {sum(values):g}, outside rounding tolerance")
    result = {
        "status": "parse_error" if validation_errors else ("available" if available else "insufficient_data"),
        **market_lines,
        **fields,
        "source_differential": source_diff,
        "favored_selection": favored,
        "sharp_bet_count": counts["sharp"],
        "mush_bet_count": counts["mush"],
        "ranked_bet_count": counts["sharp"] + counts["mush"] if counts["sharp"] is not None and counts["mush"] is not None else None,
        "total_bet_count": total_bets,
        "total_money_risked": total_money,
        "source_url": source_url,
        "source_updated_at": None,
        "fetched_at": fetched_at,
        "graph_checked_at": fetched_at,
    }
    if graph:
        result["graph"] = graph
    if validation_errors:
        result["validation_errors"] = validation_errors
    if etag:
        result["source_etag"] = etag
    if last_modified:
        result["source_last_modified"] = last_modified
    return result


def source_page_dates(event: dict) -> list[date]:
    start = get_event_time(event)
    if not start:
        return []
    central_date = start.astimezone(ZoneInfo("America/Chicago")).date()
    utc_date = start.date()
    return list(dict.fromkeys((central_date, utc_date)))


def refresh_interval(event: dict, prior_market: dict | None, now: datetime) -> timedelta:
    start = get_event_time(event)
    hours = (start - now).total_seconds() / 3600 if start else 0
    status = str((prior_market or {}).get("status") or "")
    if status in ("available", "stale"):
        if hours <= 2: return timedelta(minutes=30)
        if hours <= 12: return timedelta(hours=1)
        if hours <= 48: return timedelta(hours=3)
        if hours <= 168: return timedelta(hours=12)
        return timedelta(hours=24)
    if hours <= 12: return timedelta(minutes=30)
    if hours <= 48: return timedelta(hours=2)
    return timedelta(hours=12)


def market_due(event: dict, previous_market: dict | None, now: datetime) -> bool:
    if not previous_market:
        return True
    # One-time backfill for cached markets published before graph files were
    # added. Persist graph_checked_at even when Juice Reel has no graph, so
    # unsupported markets do not consume the live request budget every run.
    if not isinstance(previous_market.get("graph"), dict) and not previous_market.get("graph_checked_at"):
        return True
    fetched = get_event_time({"commence_time": previous_market.get("fetched_at")})
    if fetched is None:
        try:
            fetched = datetime.fromisoformat(str(previous_market.get("fetched_at", "")).replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, TypeError):
            return True
    return now - fetched >= refresh_interval(event, previous_market, now)


def market_url_changed_to_analysis(previous_market: dict | None, current_url: str) -> bool:
    """Immediately refresh data previously scraped from an odds-only route."""
    previous_url = str((previous_market or {}).get("source_url") or "")
    previous_path = urlparse(previous_url).path
    current_path = urlparse(current_url).path
    return "/markets/" in previous_path and "/analysis/" in current_path


def cached_event_for(app_event: dict, previous: dict[str, dict]) -> dict | None:
    event_id = event_key(app_event)
    candidate = previous.get(event_id)
    if candidate:
        same, _ = same_teams(app_event, candidate)
        left, right = get_event_time(app_event), get_event_time(candidate)
        if same and left and right and abs((left - right).total_seconds()) <= 36 * 3600:
            return candidate
    for old in previous.values():
        same, _ = same_teams(app_event, old)
        left, right = get_event_time(app_event), get_event_time(old)
        if same and left and right and abs((left - right).total_seconds()) <= 36 * 3600:
            return old
    return None


def match_schedule_card(app_event: dict, cards: list[dict]) -> tuple[dict | None, bool]:
    possible = []
    app_time = get_event_time(app_event)
    if not app_time:
        return None, False
    for card in cards:
        if event_sport(card) != event_sport(app_event):
            continue
        same, reversed_teams = same_teams(app_event, card)
        source_time = get_event_time(card)
        if not same or not source_time:
            continue
        delta = abs((app_time - source_time).total_seconds())
        if delta <= 36 * 3600:
            possible.append((delta, card, reversed_teams))
    possible.sort(key=lambda row: row[0])
    if not possible:
        return None, False
    if len(possible) > 1 and possible[1][0] - possible[0][0] < 5 * 60:
        return None, False
    return possible[0][1], possible[0][2]


def _run_bounded(tasks: Iterable[tuple[Any, Callable[[], Any]]], concurrency: int,
                 stop_event: threading.Event) -> list[tuple[Any, Any, Exception | None]]:
    pending_tasks = iter(tasks)
    results: list[tuple[Any, Any, Exception | None]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, 6))) as pool:
        active = {}
        exhausted = False
        while active or not exhausted:
            while len(active) < max(1, min(concurrency, 6)) and not exhausted and not stop_event.is_set():
                try:
                    key, fn = next(pending_tasks)
                except StopIteration:
                    exhausted = True
                    break
                active[pool.submit(fn)] = key
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                key = active.pop(future)
                try:
                    results.append((key, future.result(), None))
                except Exception as exc:  # reported to caller as a market or sport failure
                    if isinstance(exc, AccessRestricted):
                        stop_event.set()
                    results.append((key, None, exc))
        return results


def load_app_events(sports: set[str], budget: RequestBudget,
                    previous_payloads: dict[str, dict]) -> tuple[list[dict], dict[str, str]]:
    events: list[dict] = []
    failures: dict[str, str] = {}
    for sport in sorted(sports):
        try:
            payload = fetch_json(RTM_INDEX_URL.format(sport=sport), budget)
            rows = payload.get("events") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise ValueError("game-odds index has no events list")
            events.extend({**row, "sport": sport} for row in rows if isinstance(row, dict))
        except Exception as exc:
            failures[sport] = "fetch_error"
            old = previous_payloads.get(sport, {})
            for event in old.get("events", []) if isinstance(old, dict) else []:
                if not isinstance(event, dict):
                    continue
                events.append({
                    "event_id": event.get("event_id"), "sport": sport,
                    "home_team": event.get("home_team"), "away_team": event.get("away_team"),
                    "home_abbr": event.get("home_abbr"), "away_abbr": event.get("away_abbr"),
                    "commence_time": event.get("commence_time"), "status": event.get("status", "scheduled"),
                })
    return events, failures


def collect_live_sources(selected_sports: set[str], previous_payloads: dict[str, dict],
                         now: datetime, max_requests: int = 240,
                         concurrency: int = 4, debug: bool = False) -> tuple[list[dict], list[dict], dict[str, str], int]:
    budget = RequestBudget(max_requests)
    stop_event = threading.Event()
    app_events, schedule_failures = load_app_events(selected_sports, budget, previous_payloads)
    eligible = [event for event in app_events if event_sport(event) in selected_sports and event_is_in_window(event, now)]
    previous_by_sport: dict[str, dict[str, dict]] = {}
    for sport, payload in previous_payloads.items():
        previous_by_sport[sport] = {str(event.get("event_id")): event for event in payload.get("events", []) if isinstance(event, dict)}

    app_to_old: dict[str, dict | None] = {}
    missing_route_events: list[dict] = []
    for app_event in eligible:
        sport = event_sport(app_event)
        old = cached_event_for(app_event, previous_by_sport.get(sport, {}))
        app_to_old[app_key(app_event)] = old
        if not old or not old.get("source_url"):
            missing_route_events.append(app_event)

    # Discover source event cards from their date-selected league pages. The
    # dates include both Central and UTC to cover games crossing midnight.
    schedule_urls: dict[str, tuple[str, str]] = {}
    for event in missing_route_events:
        sport, league = event_sport(event), LEAGUES[event_sport(event)]
        for source_date in source_page_dates(event):
            url = f"{BASE_URL}/leagues/{league}?date={source_date.isoformat()}"
            schedule_urls[url] = (sport, league)
    schedule_cards: dict[str, list[dict]] = {sport: [] for sport in selected_sports}
    schedule_tasks = []
    for url, (sport, league) in schedule_urls.items():
        def task(url=url, league=league):
            html, _, status = request_html(url, budget, stop_event)
            if status == 404:
                return []
            return parse_schedule(html or "", league)
        schedule_tasks.append((url, task))
    for url, cards, error in _run_bounded(schedule_tasks, concurrency, stop_event):
        sport, _ = schedule_urls[url]
        if error:
            if isinstance(error, AccessRestricted):
                for failed_sport in selected_sports:
                    schedule_failures[failed_sport] = "access_restricted"
            elif isinstance(error, RequestBudgetExceeded):
                pass
            else:
                schedule_failures.setdefault(sport, "fetch_error")
            if debug:
                print(f"schedule fetch failed: {url}: {error}")
        else:
            schedule_cards[sport].extend(cards or [])

    for sport, cards in schedule_cards.items():
        schedule_cards[sport] = list({card["source_event_id"]: card for card in cards}.values())

    source_events: list[dict] = []
    event_market_urls: dict[str, dict[str, str]] = {}
    event_sources: dict[str, dict] = {}
    due_markets: list[tuple[str, str, str, dict | None]] = []
    matched_apps: dict[str, tuple[dict, bool]] = {}
    for app_event in eligible:
        sport = event_sport(app_event)
        event_id = app_key(app_event)
        old = app_to_old.get(event_id)
        if sport in schedule_failures:
            continue
        cached_match = None
        if old and old.get("source_url"):
            same, reversed_teams = same_teams(app_event, old)
            if same:
                cached_match = (old, reversed_teams)
        if not cached_match:
            cached_match = match_schedule_card(app_event, schedule_cards.get(sport, []))
        if not cached_match or cached_match[0] is None:
            continue
        cached, reversed_teams = cached_match
        if old and cached is old:
            event_source = {
                "event_id": old.get("source_event_id") or old.get("event_id"),
                "source_event_id": old.get("source_event_id") or old.get("event_id"),
                "sport": sport, "league": LEAGUES[sport],
                "home_team": old.get("home_team"),
                "away_team": old.get("away_team"),
                "commence_time": old.get("commence_time"),
                "source_url": old.get("source_url"), "markets": {},
            }
            cached_markets = old.get("markets", {})
            market_urls = {name: market.get("source_url") for name, market in cached_markets.items() if isinstance(market, dict) and market.get("source_url")}
            # Prior snapshots store markets in the prior RTM orientation. The
            # final assembly remaps them if this event's home/away order changed.
            for market_name in ("moneyline", "spread", "total"):
                market = cached_markets.get(market_name)
                if not isinstance(market, dict):
                    continue
                raw = dict(market)
                event_source["markets"][market_name] = raw
            event_market_urls[event_id] = market_urls
            event_sources[event_id] = event_source
            matched_apps[event_id] = (event_source, reversed_teams)
            # Older published snapshots can cache odds-comparison URLs for
            # moneyline/total instead of the `/analysis/` pages that contain
            # SharpMush splits. Rediscover these routes immediately so the
            # stale URLs are migrated before refreshing market data.
            has_odds_only_market_urls = any(
                "/markets/" in urlparse(url).path for url in market_urls.values()
            )
            if has_odds_only_market_urls:
                due_markets.append((event_id, "__discover__", str(event_source.get("source_url") or ""), None))
            else:
                for market_name in ("moneyline", "spread", "total"):
                    old_market = cached_markets.get(market_name) if isinstance(cached_markets, dict) else None
                    if market_due(app_event, old_market, now):
                        due_markets.append((event_id, market_name, market_urls.get(market_name, ""), old_market))
        else:
            event_source = cached
            market_urls = {}
            event_market_urls[event_id] = market_urls
            event_sources[event_id] = event_source
            matched_apps[event_id] = (event_source, reversed_teams)
            # Fetch the actual detail page to discover exact market paths.
            due_markets.append((event_id, "__discover__", str(event_source.get("source_url") or ""), None))

    # For cached events with missing market paths, request their event page too.
    for event in eligible:
        event_id = app_key(event)
        if event_id in event_sources and any(
            market_due(event, event_sources[event_id].get("markets", {}).get(name), now)
            and not event_market_urls.get(event_id, {}).get(name)
            for name in ("moneyline", "spread", "total")
        ) and not any(item[0] == event_id and item[1] == "__discover__" for item in due_markets):
            due_markets.append((event_id, "__discover__", str(event_sources[event_id].get("source_url") or ""), None))

    # Read event pages when market URLs are absent or cached odds-only URLs
    # need to be migrated. Analysis paths are discovered from the page rather
    # than assumed from a URL template.
    discovery_events = {}
    for event_id, name, url, _ in due_markets:
        if name == "__discover__" and url:
            discovery_events[event_id] = url
    existing_market_requests = sum(1 for _, name, url, _ in due_markets if name != "__discover__" and url)
    remaining_for_discovery = max(0, budget.maximum - budget.used - existing_market_requests)
    # Reserve one event page, one analysis-navigation page, and three market
    # pages for each new event. This avoids spending the budget discovering
    # routes without refreshing actual market data.
    discovery_limit = remaining_for_discovery // 5
    event_by_app_key = {app_key(event): event for event in eligible}
    ordered_discoveries = sorted(
        discovery_events.items(),
        key=lambda item: (
            get_event_time(event_by_app_key[item[0]]) or datetime.max.replace(tzinfo=timezone.utc),
            item[0],
        ),
    )
    by_sport: dict[str, list[tuple[str, str]]] = {}
    for item in ordered_discoveries:
        sport = event_sport(event_by_app_key[item[0]])
        by_sport.setdefault(sport, []).append(item)
    fair_quota = max(1, (discovery_limit + len(by_sport) - 1) // len(by_sport)) if by_sport and discovery_limit else 0
    selected_discoveries = [item for items in by_sport.values() for item in items[:fair_quota]]
    selected_keys = {item[0] for item in selected_discoveries}
    fill = [item for item in ordered_discoveries if item[0] not in selected_keys]
    selected_discoveries = sorted(selected_discoveries, key=lambda item: ordered_discoveries.index(item))[:discovery_limit]
    if len(selected_discoveries) < discovery_limit:
        selected_discoveries.extend(fill[:discovery_limit - len(selected_discoveries)])
    discovery_tasks = [
        (event_id, lambda url=url: request_html(url, budget, stop_event))
        for event_id, url in selected_discoveries
    ]
    discovery_results = _run_bounded(discovery_tasks, concurrency, stop_event)
    discovered_events: set[str] = set()
    discovery_status: dict[str, str] = {}
    analysis_navigation_tasks = []
    for event_id, result, error in discovery_results:
        if error:
            discovery_status[event_id] = "access_restricted" if isinstance(error, AccessRestricted) else "fetch_error"
            if isinstance(error, AccessRestricted):
                for sport in selected_sports:
                    schedule_failures[sport] = "access_restricted"
            if debug:
                print(f"event page discovery failed: event_id={event_id}: {error}")
            continue
        html, headers, status = result
        discovered_events.add(event_id)
        if status == 404:
            discovery_status[event_id] = "not_available"
            continue
        event_url = str(event_sources[event_id].get("source_url") or "")
        links = parse_market_links(html or "", event_url)
        event_market_urls[event_id] = links
        if needs_analysis_navigation(links):
            navigation_url = next((url for url in links.values() if "/analysis/" in urlparse(url).path), None)
            if not navigation_url:
                navigation_url = next(iter(links.values()))
            analysis_navigation_tasks.append((event_id, lambda url=navigation_url: request_html(url, budget, stop_event)))

    # The current Juice Reel event page often links only to its default market.
    # That discovered analysis page contains the sibling full-game market links.
    for event_id, result, error in _run_bounded(analysis_navigation_tasks, concurrency, stop_event):
        if error:
            discovery_status[event_id] = "access_restricted" if isinstance(error, AccessRestricted) else "fetch_error"
            if debug:
                print(f"analysis navigation failed: event_id={event_id}: {error}")
            continue
        html, _, status = result
        if status == 404:
            discovery_status[event_id] = "not_available"
            continue
        event_url = str(event_sources[event_id].get("source_url") or "")
        sibling_links = parse_market_links(html or "", event_url)
        event_market_urls.setdefault(event_id, {}).update(sibling_links)

    # Rebuild market refresh jobs now that exact source analysis links are known.
    market_jobs: list[tuple[str, str, str, dict | None]] = []
    for event in eligible:
        event_id = app_key(event)
        source_event = event_sources.get(event_id)
        if not source_event:
            continue
        old = app_to_old.get(event_id)
        old_markets = old.get("markets", {}) if old else {}
        urls = event_market_urls.get(event_id, {})
        for market_name in ("moneyline", "spread", "total"):
            previous_market = old_markets.get(market_name) if isinstance(old_markets, dict) else None
            if market_due(event, previous_market, now) or market_url_changed_to_analysis(previous_market, urls.get(market_name, "")):
                market_jobs.append((event_id, market_name, urls.get(market_name, ""), previous_market))
    # Nearest and never-fetched markets first; then preserve stable ordering.
    def priority(job: tuple[str, str, str, dict | None]) -> tuple[float, int]:
        event_id, _, _, previous_market = job
        event = next(row for row in eligible if app_key(row) == event_id)
        start = get_event_time(event)
        hours = (start - now).total_seconds() / 3600 if start else 0
        fetched_at = str((previous_market or {}).get("fetched_at") or "")
        return (max(-1000, hours), 0 if not fetched_at else 1)
    market_jobs.sort(key=priority)

    market_tasks = []
    for event_id, market_name, url, previous_market in market_jobs:
        if not url:
            continue
        def task(event_id=event_id, market_name=market_name, url=url, previous_market=previous_market):
            etag = previous_market.get("source_etag") if isinstance(previous_market, dict) else None
            modified = previous_market.get("source_last_modified") if isinstance(previous_market, dict) else None
            html, headers, status = request_html(url, budget, stop_event, etag, modified)
            if status == 304 and previous_market:
                return dict(previous_market)
            if status == 404:
                return {"status": "not_available", "source_url": url, "fetched_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z")}
            if not html:
                raise ValueError("empty market page")
            event_source = event_sources[event_id]
            return parse_market_page(
                html, market_name, str(event_source.get("home_team") or ""),
                str(event_source.get("away_team") or ""), url,
                now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                headers.get("etag"), headers.get("last-modified"),
            )
        market_tasks.append(((event_id, market_name, url), task))

    fetched_markets: dict[str, dict[str, dict]] = {}
    for (event_id, market_name, url), result, error in _run_bounded(market_tasks, concurrency, stop_event):
        if error:
            status = "access_restricted" if isinstance(error, AccessRestricted) else "fetch_error"
            fetched_markets.setdefault(event_id, {})[market_name] = {"status": status, "source_url": url}
            if debug:
                print(f"market fetch failed: {event_id} {market_name} {url}: {error}")
        else:
            fetched_markets.setdefault(event_id, {})[market_name] = result

    # Assemble source records for the fixture-tested normalizer. Cached markets
    # that were not due are retained; request-budget misses are marked stale.
    line_jobs: list[tuple[str, str, str, Any, dict]] = []
    for app_event in eligible:
        event_id = app_key(app_event)
        sport = event_sport(app_event)
        source = event_sources.get(event_id)
        if not source:
            continue
        old = app_to_old.get(event_id)
        prior_markets = old.get("markets", {}) if old else {}
        source_markets: dict[str, dict] = {}
        for market_name in ("moneyline", "spread", "total"):
            fresh = fetched_markets.get(event_id, {}).get(market_name)
            prior = prior_markets.get(market_name) if isinstance(prior_markets, dict) else None
            if fresh is not None:
                if fresh.get("status") in ("fetch_error", "access_restricted") and prior:
                    source_markets[market_name] = {**prior, "status": "fetch_error"}
                else:
                    old_graph = prior.get("graph") if isinstance(prior, dict) else None
                    new_graph = fresh.get("graph") if isinstance(fresh, dict) else None
                    if isinstance(old_graph, dict) and isinstance(new_graph, dict):
                        cached_values = old_graph.get("by_bet_value")
                        if isinstance(cached_values, dict):
                            new_graph["by_bet_value"] = {**cached_values, **(new_graph.get("by_bet_value") or {})}
                    source_markets[market_name] = fresh
            elif prior:
                stale = dict(prior)
                if market_due(app_event, prior, now):
                    stale["status"] = "stale" if prior.get("status") in ("available", "stale") else prior.get("status")
                source_markets[market_name] = stale
            else:
                url = event_market_urls.get(event_id, {}).get(market_name)
                missing_status = discovery_status.get(event_id)
                if url:
                    status = "fetch_error"
                elif missing_status:
                    status = missing_status
                else:
                    status = "not_available" if event_id in discovered_events else "insufficient_data"
                source_markets[market_name] = {"status": status, "source_url": url}
            market_record = source_markets[market_name]
            graph = market_record.get("graph") if isinstance(market_record, dict) else None
            if market_name in ("spread", "total") and isinstance(graph, dict) and graph.get("source_event_id") and graph.get("bet_key"):
                cached_values = graph.get("by_bet_value") if isinstance(graph.get("by_bet_value"), dict) else {}
                for option in graph.get("bet_value_options", []):
                    value = option_value(option)
                    key = option_key(value) if value is not None else ""
                    if not key or key.lower() in ("all", "any"):
                        continue
                    cached = cached_values.get(key)
                    cached_at = None
                    if isinstance(cached, dict) and cached.get("status") in ("available", "not_available"):
                        try:
                            cached_at = datetime.fromisoformat(str(cached.get("fetched_at") or "").replace("Z", "+00:00"))
                        except ValueError:
                            cached_at = None
                    # A 24-hour refresh window spreads per-line requests over the
                    # publisher's existing 30-minute schedule and request cap.
                    if cached_at and cached_at.tzinfo is None:
                        cached_at = cached_at.replace(tzinfo=timezone.utc)
                    if not cached_at or now - cached_at.astimezone(timezone.utc) >= timedelta(hours=24):
                        line_jobs.append((event_id, market_name, key, value, graph))
        event_source = dict(source)
        _, reversed_teams = matched_apps.get(event_id, (event_source, False))
        if reversed_teams:
            for market_name, market in source_markets.items():
                if market_name in ("moneyline", "spread"):
                    market["home"], market["away"] = market.get("away"), market.get("home")
                    if market.get("favored_selection") in ("home", "away"):
                        market["favored_selection"] = "home" if market["favored_selection"] == "away" else "away"
                    if market_name == "spread":
                        market["home_line"], market["away_line"] = market.get("away_line"), market.get("home_line")
        event_source["markets"] = source_markets
        event_source["home_team"] = app_event.get("home_team") or app_event.get("home")
        event_source["away_team"] = app_event.get("away_team") or app_event.get("away")
        event_source["commence_time"] = app_event.get("commence_time") or app_event.get("start_time") or app_event.get("date")
        source_events.append(event_source)

    # The source exposes each spread/total number as its own filtered graph.
    # Fetch as many missing/stale line datasets as fit in the already bounded
    # request budget; unfilled values are retried on the next workflow run.
    remaining_line_requests = max(0, budget.maximum - budget.used)
    line_jobs.sort(key=lambda item: (
        get_event_time(next((row for row in eligible if app_key(row) == item[0]), {})) or datetime.max.replace(tzinfo=timezone.utc),
        0 if item[4].get("by_bet_value", {}).get(item[2]) is None else 1,
        item[0], item[1], item[2],
    ))
    # Round-robin across games and markets so one game with many line options
    # cannot consume the whole budget before other games get any line data.
    grouped_line_jobs: dict[tuple[str, str], list[tuple[str, str, str, Any, dict]]] = {}
    for job in line_jobs:
        grouped_line_jobs.setdefault((job[0], job[1]), []).append(job)
    selected_line_jobs = []
    group_rows = list(grouped_line_jobs.values())
    for offset in range(max((len(group) for group in group_rows), default=0)):
        for group in group_rows:
            if offset < len(group) and len(selected_line_jobs) < remaining_line_requests:
                selected_line_jobs.append(group[offset])
        if len(selected_line_jobs) >= remaining_line_requests:
            break
    line_tasks = []
    for event_id, market_name, key, value, graph in selected_line_jobs:
        query = urlencode({"betKey": graph["bet_key"], "betValues": str(value)})
        url = f"{BASE_URL}/api/events/{graph['source_event_id']}/sharpmush?{query}"
        def task(url=url, value=value):
            body, _, status = request_html(url, budget, stop_event, accept="application/json")
            fetched_at = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            if status == 404:
                return {"status": "not_available", "bet_value": value, "fetched_at": fetched_at}
            raw = json.loads(body or "null")
            # The filtered endpoint wraps its graph payload as {success, data},
            # unlike the initialSharp object embedded in the page HTML.
            if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
                raw = raw["data"]
            if not isinstance(raw, dict) or not isinstance(raw.get("chartPoints"), list):
                raise ValueError("filtered graph response is missing chartPoints")
            return {"status": "available", "bet_value": value, **normalize_graph_dataset(raw, fetched_at)}
        line_tasks.append(((event_id, market_name, key, value), task))
    job_graphs = {(event_id, market_name, key): graph for event_id, market_name, key, value, graph in selected_line_jobs}
    for (event_id, market_name, key, value), result, error in _run_bounded(line_tasks, concurrency, stop_event):
        graph = job_graphs.get((event_id, market_name, key))
        if not isinstance(graph, dict):
            continue
        graph.setdefault("by_bet_value", {})[key] = result if not error else {
            "status": "fetch_error", "bet_value": value,
            "fetched_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        }
        if error and debug:
            print(f"filtered graph fetch failed: {event_id} {market_name} {key}: {error}")

    for sport in selected_sports:
        if sport in schedule_failures and schedule_failures[sport] == "fetch_error":
            # Missing RTM schedule data means we cannot safely infer an empty
            # event set. Reuse prior events as stale records where possible.
            continue
    if debug:
        print(f"Live collection used {budget.used}/{budget.maximum} HTTP requests; app_events={len(eligible)}; source_matches={len(source_events)}; filtered_graph_lines={len(selected_line_jobs)}; deferred_graph_lines={max(0, len(line_jobs) - len(selected_line_jobs))}")
    return eligible, source_events, schedule_failures, budget.used

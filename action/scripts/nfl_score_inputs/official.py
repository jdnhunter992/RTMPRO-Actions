"""Read structured injury fields only. Ignore editorial copy and unrelated games."""

import re
import unicodedata

PRACTICE = {
    "DNP": "DNP",
    "NP": "DNP",
    "DID NOT PARTICIPATE IN PRACTICE": "DNP",
    "DID NOT PARTICIPATE": "DNP",
    "FULL PARTICIPATION IN PRACTICE": "FULL",
    "FULL": "FULL",
    "FP": "FULL",
    "LP": "LIMITED",
    "LIMITED": "LIMITED",
    "LIMITED PARTICIPATION IN PRACTICE": "LIMITED",
    "FULL PARTICIPATION": "FULL",
    "LIMITED PARTICIPATION": "LIMITED",
}
LABELS = {
    "CARDINALS": "ARI",
    "FALCONS": "ATL",
    "RAVENS": "BAL",
    "BILLS": "BUF",
    "PANTHERS": "CAR",
    "BEARS": "CHI",
    "BENGALS": "CIN",
    "BROWNS": "CLE",
    "COWBOYS": "DAL",
    "BRONCOS": "DEN",
    "LIONS": "DET",
    "PACKERS": "GB",
    "TEXANS": "HOU",
    "COLTS": "IND",
    "JAGUARS": "JAX",
    "CHIEFS": "KC",
    "RAIDERS": "LV",
    "CHARGERS": "LAC",
    "RAMS": "LA",
    "DOLPHINS": "MIA",
    "VIKINGS": "MIN",
    "PATRIOTS": "NE",
    "SAINTS": "NO",
    "GIANTS": "NYG",
    "JETS": "NYJ",
    "EAGLES": "PHI",
    "STEELERS": "PIT",
    "49ERS": "SF",
    "SEAHAWKS": "SEA",
    "BUCCANEERS": "TB",
    "TITANS": "TEN",
    "COMMANDERS": "WAS",
    "BOLTS": "LAC",
    "NINERS": "SF",
    "WASHINGTON": "WAS",
    "BUCS": "TB",
    "PATS": "NE",
}
ALIASES = {
    "LAR": "LA",
    "WSH": "WAS",
    "WFT": "WAS",
    "JAC": "JAX",
    "AZ": "ARI",
    "SD": "LAC",
    "OAK": "LV",
    "STL": "LA",
    "KCC": "KC",
    "SFO": "SF",
    "TBB": "TB",
    "GBP": "GB",
    "NOS": "NO",
    "LVS": "LV",
    "NEP": "NE",
}
CLUBS = {
    "ARI": "azcardinals",
    "ATL": "atlantafalcons",
    "BAL": "baltimoreravens",
    "BUF": "buffalobills",
    "CAR": "panthers",
    "CHI": "chicagobears",
    "CIN": "bengals",
    "CLE": "clevelandbrowns",
    "DAL": "dallascowboys",
    "DEN": "denverbroncos",
    "DET": "detroitlions",
    "GB": "packers",
    "HOU": "houstontexans",
    "IND": "colts",
    "JAX": "jaguars",
    "KC": "chiefs",
    "LV": "raiders",
    "LAC": "chargers",
    "LA": "therams",
    "MIA": "miamidolphins",
    "MIN": "vikings",
    "NE": "patriots",
    "NO": "neworleanssaints",
    "NYG": "giants",
    "NYJ": "newyorkjets",
    "PHI": "philadelphiaeagles",
    "PIT": "steelers",
    "SF": "49ers",
    "SEA": "seahawks",
    "TB": "buccaneers",
    "TEN": "tennesseetitans",
    "WAS": "commanders",
}
OUTDOOR = [
    "BAL00",
    "BER00",
    "BOS00",
    "BOS99",
    "BRG00",
    "BUF00",
    "CAR00",
    "CHI98",
    "CHI99",
    "CIN00",
    "CIN99",
    "CLE00",
    "DAL99",
    "DEN00",
    "DEN99",
    "DUB00",
    "FRA00",
    "GER00",
    "GNB00",
    "JAX00",
    "KAN00",
    "LAX97",
    "LAX99",
    "LON00",
    "LON01",
    "LON02",
    "MEL00",
    "MEX00",
    "MIA00",
    "MIN98",
    "MUN01",
    "NAS00",
    "NYC00",
    "NYC01",
    "OAK00",
    "PAR00",
    "PHI00",
    "PHI99",
    "PHO99",
    "PIT00",
    "PIT99",
    "RIO00",
    "SAO00",
    "SDG00",
    "SEA00",
    "SEA99",
    "SFO00",
    "SFO01",
    "TAM00",
    "WAS00",
]
COORDINATES = {
    "ARI": [33.5276, -112.2626],
    "ATL": [33.7554, -84.4008],
    "BAL": [39.2779, -76.6227],
    "BUF": [42.7738, -78.7851],
    "CAR": [35.2258, -80.8528],
    "CHI": [41.8623, -87.6167],
    "CIN": [39.0954, -84.516],
    "CLE": [41.5061, -81.6995],
    "DAL": [32.7473, -97.0945],
    "DEN": [39.7439, -105.0201],
    "DET": [42.34, -83.0456],
    "GB": [44.5013, -88.0622],
    "HOU": [29.6847, -95.4107],
    "IND": [39.7601, -86.1639],
    "JAX": [30.3239, -81.6373],
    "KC": [39.0489, -94.4839],
    "LV": [36.0909, -115.1833],
    "LAC": [33.9535, -118.3392],
    "LA": [33.9535, -118.3392],
    "MIA": [25.958, -80.2389],
    "MIN": [44.9738, -93.2575],
    "NE": [42.0909, -71.2643],
    "NO": [29.9511, -90.0812],
    "NYG": [40.8136, -74.0745],
    "NYJ": [40.8136, -74.0745],
    "PHI": [39.9008, -75.1675],
    "PIT": [40.4468, -80.0158],
    "SF": [37.4033, -121.9694],
    "SEA": [47.5952, -122.3316],
    "TB": [27.9759, -82.5033],
    "TEN": [36.1665, -86.7713],
    "WAS": [38.9076, -76.8645],
}
EXCLUDE = re.compile(
    "\\b(?:not injury|not[ -]injury|resting|personal matter|suspended|non[ -]injury)\\b", re.I
)


def team(code):
    code = str(code).strip().upper()
    return ALIASES.get(code, code)


def canonical(text):
    if not isinstance(text, str):
        return ""
    ascii_name = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub("[^a-z0-9]", "", re.sub(r"\s+(?:jr|sr|ii|iii|iv|v)\.?\s*$", "", ascii_name))


def clean(s):
    return " ".join(
        s.replace("\u200b", "")
        .replace("\ufeff", "")
        .replace("’", "'")
        .replace("–", "-")
        .replace("—", "-")
        .split()
    )


def nfl_tables(doc):
    """Match a report to its heading and opponent, even when only one side has filed."""
    out = {}
    for unit in doc.xpath('//section[contains(@class,"nfl-o-injury-report__unit")]'):
        clubs = [team(e.text_content()) for e in unit.xpath('.//span[contains(@class,"team-abbreviation")]')]
        if len(clubs) != 2 or any(t not in CLUBS for t in clubs) or clubs[0] == clubs[1]:
            continue
        for tbl in unit.xpath(".//table"):
            title = tbl.getparent().getprevious()
            if title is None:
                continue
            club = LABELS.get(clean(title.text_content()).upper())
            if club not in clubs:
                continue
            rows = []
            for tr in tbl.xpath(".//tbody/tr"):
                cells = [clean(e.text_content()) for e in tr.xpath("./td")]
                if len(cells) != 5 or not cells[0]:
                    continue
                name, role, inj, pr, status = cells
                rows.append((name, role, inj, PRACTICE.get(pr.upper(), ""), status.upper()))
            out[club] = (clubs[1 - clubs.index(club)], rows)
    return out


def team_tables(doc, week):
    match = doc.xpath("//option[@selected]/@value")
    if not any(v.endswith(f"/REG-{week}") for v in match):
        return {}
    out = {}
    for tbl in doc.xpath("//table"):
        title = tbl.getparent().getprevious()
        if title is None:
            continue
        t = LABELS.get(clean(title.text_content()).split(" ")[-1].upper())
        if not t:
            continue
        heads = [clean(a.text_content()) for a in tbl.xpath(".//th")]
        if not heads or "status" not in heads[-1].lower():
            continue
        rows = []
        for tr in tbl.xpath(".//tbody/tr"):
            cells = [clean(e.text_content()) for e in tr.xpath("./td")]
            if len(cells) < 5:
                continue
            name, role, inj = cells[:3]
            pr = next((PRACTICE[s.upper()] for s in cells[-2:2:-1] if s.upper() in PRACTICE), "")
            rows.append((name, role, inj, pr, cells[-1].upper().strip(" -()")))
        out[t] = rows
    return out

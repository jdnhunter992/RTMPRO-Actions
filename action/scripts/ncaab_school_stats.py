"""Optional public school game logs for teams with incomplete ESPN schedules.

The keys are ESPN school IDs. Logs are checked against the season and their
own score columns before they can replace the ESPN-only sample.
"""
import datetime as dt
import html
import re
from concurrent.futures import ThreadPoolExecutor

SCHOOLS = {
    '2075': 'https://bsubulldogs.com/sports/mens-basketball/stats/{season}',
    '108862': 'https://gogryphons.com/sports/mens-basketball/stats/{season}',
    '131784': 'https://regentroyals.com/sports/mens-basketball/stats/{season}',
    '123350': 'https://gilbert.parkathletics.com/sports/mens-basketball/stats/{season}',
    '507': 'https://www.gpacsports.com/sports/mbkb/{season}/teams/concordiane',
    '109670': 'https://www.lpuwarriors.com/sports/mbkb/{season}/teams/lifepacific',
}


def clean(value):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', value)).split())


def tables(document):
    for table in re.findall(r'<table\b.*?</table>', document, re.I | re.S):
        rows = []
        for tr in re.findall(r'<tr\b.*?</tr>', table, re.I | re.S):
            row = [clean(c) for c in re.findall(r'<t[dh]\b.*?</t[dh]>', tr, re.I | re.S)]
            if row:
                rows.append(row)
        if rows:
            yield clean(table[:table.index('<tr')]).lower(), rows[0], rows[1:]


def count(cell):
    return int(float(cell)) if re.fullmatch(r'\d+(?:\.0+)?', cell) else None


def shooting(fields):
    stats = {}
    for key, pair in zip(('field_goals', 'three_point_field_goals', 'free_throws'), fields):
        made, attempts = map(int, pair.split('-'))
        if not 0 <= made <= attempts:
            raise ValueError('Invalid shooting totals')
        stats[key + '_made'] = made
        stats[key + '_attempted'] = attempts
    return stats


def sidearm_games(document):
    opponents = {}
    games = []
    for title, headers, rows in tables(document):
        if not title.startswith('game by game - ') or headers[:5] != ['Opponent', 'Date', 'Score', 'W/L', 'FGM/A']:
            continue
        if headers[10:20] != ['OFF', 'DEF', 'TOT', 'AVG', 'PF', 'AST', 'TO', 'BLK', 'STL', 'PTS']:
            continue
        for row in rows:
            if len(row) < 20 or row[3] not in ('W', 'L'):
                continue
            date = dt.datetime.strptime(row[1], '%m/%d/%y').date()
            stats = shooting(row[4:10:2])
            stats.update(zip(('offensive_rebounds', 'defensive_rebounds', 'total_rebounds', 'fouls',
                              'assists', 'turnovers', 'blocks', 'steals'), map(count, row[10:13] + row[14:19])))
            points, against = map(int, row[2].split('-'))
            if count(row[19]) != points or (points > against) != (row[3] == 'W'):
                continue
            if 'opponent' in title:
                opponents[date, against, points] = stats
            elif 'team statistics' in title:
                games.append((date, row[0], points, against, stats))
    for date, name, points, against, stats in games:
        yield date, name, points, against, stats, opponents.get((date, points, against))


def presto_games(document, year):
    # The conference layout has one table per category. The school layout
    # combines all of the team's stats and may omit opponent box scores.
    logs = {}
    for title, headers, rows in tables(document):
        if headers[:3] != ['Date', 'Opponent', 'Score'] or len(headers) < 5:
            continue
        opponent = title.startswith('opponent')
        for row in rows:
            if len(row) != len(headers) or not re.match(r'^[WL],', row[2]):
                continue
            key = tuple(row[:3])
            stats = logs.setdefault(key, ({}, {}))[int(opponent)]
            values = dict(zip(headers[3:], row[3:]))
            if 'fg' in values:
                stats.update(shooting(values[k] for k in ('fg', '3pt', 'ft') if k in values))
                stats['team_score'] = count(values['pts'])
            for col, stat in (('off', 'offensive_rebounds'), ('def', 'defensive_rebounds'),
                              ('reb', 'total_rebounds'), ('ast', 'assists'), ('to', 'turnovers'),
                              ('stl', 'steals'), ('blk', 'blocks'), ('pf', 'fouls')):
                if col in values:
                    stats[stat] = count(values[col])
    for (day, name, result), (stats, opponent) in logs.items():
        parts = re.search(r'(\d+)-(\d+)', result)
        if not parts or 'field_goals_attempted' not in stats:
            continue
        points, against = sorted(map(int, parts.groups()), reverse=result.startswith('W'))
        if points != stats.get('team_score') or opponent.get('team_score', against) != against:
            continue
        month = dt.datetime.strptime(day.split()[0], '%b').month
        date = dt.date(year - int(month >= 7), month, int(day.split()[-1]))
        yield date, name, points, against, stats, opponent or None


def school_rows(document, team_id, year):
    season = f'{year-1}-{year%100:02d}'
    title = re.search(r'<title[^>]*>(.*?)</title>', document, re.I | re.S)
    if not title or season not in clean(title[1]):
        raise ValueError('Unexpected school season')
    results = list(sidearm_games(document)) or list(presto_games(document, year))
    rows = []
    seen = set()
    for date, name, points, against, stats, opponent in results:
        if not dt.date(year-1, 7, 1) <= date < dt.date(year, 7, 1):
            continue
        venue = 'away' if name.lower().startswith('at ') else 'neutral' if name.lower().startswith('vs ') or name.lower().startswith('vs. ') else 'home'
        game = f'school-{team_id}-{date}'
        if game in seen:
            raise ValueError('Duplicate school game date')
        seen.add(game)
        common = {'game_id': game, 'game_date': date.isoformat()}
        rows.append({**common, **stats, 'team_id': team_id, 'team_score': points, 'team_home_away': venue,
                     'opponent_team_id': 'opponent', 'opponent_team_score': against,
                     'opponent_team_display_name': re.sub(r'^(?:at|vs\.?)\s+', '', name, flags=re.I)})
        if opponent:
            rows.append({**common, **opponent, 'team_id': 'opponent', 'team_score': against})
    if not rows:
        raise ValueError('No verified game rows')
    return rows


def fetch_school_rows(season, division_one_ids, request_bytes):
    def load(team_id):
        url = SCHOOLS[team_id].format(season=f'{season-1}-{season%100:02d}')
        try:
            data = request_bytes(url, 'text/html', timeout=12, attempts=2)
            return team_id, school_rows(data.decode('utf-8', errors='replace'), team_id, season)
        except (ValueError, IndexError, KeyError, RuntimeError, OSError) as exc:
            print(f'WARN school stats for {team_id} ({season}): {exc}. Keeping available ESPN results.', flush=True)
            return team_id, []
    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(load, sorted(set(SCHOOLS) - division_one_ids)))

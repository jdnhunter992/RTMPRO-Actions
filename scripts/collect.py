#!/usr/bin/env python3
"""Authorized Pikkit consensus HTTP collector. Standard library only."""
import argparse
import datetime as dt
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

if __package__:
    from .stage_pikkit_consensus import RETENTION, checked_detail, timestamp
else:
    from stage_pikkit_consensus import RETENTION, checked_detail, timestamp

BASE = 'https://prod-website.pikkit.app'
MARKETS = {'moneyline': ('home', 'away'), 'spread': ('home', 'away'), 'total': ('over', 'under')}
SPORT_DAY_WINDOWS = {'MLB': 1, 'NBA': 1, 'NCAAB': 1, 'WNBA': 1, 'NHL': 1}
FLAT_PAGE_SIZE = 20
FOOTBALL_LEAGUES = ('NFL', 'NCAAFB')
DEFAULT_LEAGUES = ('MLB', 'NCAAFB', 'NBA', 'NCAAB', 'NFL', 'WNBA', 'NHL')
# Pikkit calls men's college basketball NCAAM. Keep the app's published feed
# code as NCAAB so existing frontend readers continue to use ncaab.json.
def canonical_league_code(value):
    code = str(value or '').strip().upper()
    return 'NCAAB' if code == 'NCAAM' else code


def pikkit_league_code(value):
    code = canonical_league_code(value)
    return 'NCAAM' if code == 'NCAAB' else code


# Browser-confirmed 2026 selectors. NFL and college football use different
# weekly boundaries: the NCAAFB schedule rolls to its next week on Tuesday.
# Anchoring NCAAFB to Tuesday keeps Tuesday games (such as the Nov. 3 week-10
# slate) in the new week instead of leaving them out of the previous week's
# published consensus index.
WEEK_ANCHORS = {'NFL': (dt.date(2026, 10, 14), 6), 'NCAAFB': (dt.date(2026, 10, 13), 7)}


class NoCommunityData(Exception):
    pass


class TransientSourceError(RuntimeError):
    """Only transport outages can use a verified event from the previous snapshot."""


def fetch_json(path, token, attempts=4):
    url = BASE + path
    req = Request(url, headers={'Authorization': token, 'Accept': 'application/json', 'Origin': 'https://app.pikkit.com', 'User-Agent': 'SportsEdgeAI-consensus-collector/1.0'})
    for n in range(attempts):
        try:
            with urlopen(req, timeout=35) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise RuntimeError(f'Authentication/access denied (HTTP {exc.code}) on {path}') from None
            retry_after = (exc.headers or {}).get('Retry-After', '')
            if exc.code not in (429, 500, 502, 503, 504) or (retry_after.isdigit() and int(retry_after) > 45):
                raise RuntimeError(f'HTTP {exc.code} on {path}') from None
            if n == attempts - 1:
                error = RuntimeError if exc.code == 429 else TransientSourceError
                raise error(f'HTTP {exc.code} on {path}') from None
            delay = int(retry_after) if retry_after.isdigit() else min(30, 2 ** n + random.random())
        except (URLError, TimeoutError) as exc:
            if n == attempts - 1:
                raise TransientSourceError(f'Network error on {path}: {type(exc).__name__}') from None
            delay = min(30, 2 ** n + random.random())
        time.sleep(delay)
    raise RuntimeError('Request failed')


def schedule_clock(now, utc_offset=None, start_date=None):
    """Use the same local day for Pikkit's selector and its UTC offset."""
    zone = (ZoneInfo('America/New_York') if utc_offset is None
            else dt.timezone(dt.timedelta(hours=utc_offset)))
    day = dt.date.fromisoformat(start_date) if start_date else now.astimezone(zone).date()
    # Use the requested slate's offset even on a daylight-saving changeover.
    noon = dt.datetime.combine(day, dt.time(12), tzinfo=zone)
    return day, int(noon.utcoffset().total_seconds() / 3600)


def resolve_week(league, date, override=None):
    if override is not None:
        if override < 1 or override > 25:
            raise ValueError(f'{league} week must be between 1 and 25')
        return override
    anchor_date, anchor_week = WEEK_ANCHORS[league]
    week = anchor_week + (date - anchor_date).days // 7
    if not 1 <= week <= 25:
        raise ValueError(f'Cannot infer {league} week {week} from {date}; set --{league.lower()}-week or corresponding environment variable')
    return week


def discover_league(league, date_selector, token, utc_offset=-5, request=fetch_json):
    """Discover the schedule from the sport's league page.

    NFL/NCAAFB selectors are week numbers; other leagues use YYYY-MM-DD.
    The browser-confirmed endpoints return a flat array containing 'date' and
    'event' items. An explicit pagination token, if supplied, is followed.
    """
    from urllib.parse import urlencode
    events = {}
    seen_offsets = set()
    offset = 0
    pages = 0
    while True:
        if offset in seen_offsets or pages >= 30:
            raise RuntimeError(f'{league} pagination loop/limit at {offset}')
        seen_offsets.add(offset)
        path = '/league/events?' + urlencode({
            'league': pikkit_league_code(league).lower(), 'date': date_selector,
            'offset': offset, 'utc_hour_offset': utc_offset,
        })
        response = request(path, token)
        pages += 1
        if isinstance(response, list):
            items = response
            next_offset = None
        elif isinstance(response, dict) and isinstance(response.get('events'), list):
            items = response['events']
            next_offset = response.get('next_offset', response.get('nextOffset'))
            if next_offset is None and response.get('has_more') is True:
                raise RuntimeError(f'{league} indicates further pages but has no next offset')
        else:
            raise RuntimeError(f'Unexpected {league} schedule response ({type(response).__name__})')
        previous_size = len(events)
        event_count = 0
        for item in items:
            if not isinstance(item, dict) or item.get('type') != 'event':
                continue
            event = item.get('value')
            if not isinstance(event, dict) or not event.get('_id'):
                continue
            reported = canonical_league_code(((event.get('event_info') or {}).get('league') or {}).get('short'))
            if reported and reported != league:
                raise RuntimeError(f'{league} schedule contains {reported} event')
            events[event['_id']] = event
            event_count += 1
        # The flat response interleaves date headers and game rows. It has
        # no cursor. Probe past a full page, counting only games, and stop
        # if this league ignores offsets and repeats the same page.
        if isinstance(response, list) and event_count >= FLAT_PAGE_SIZE and len(events) > previous_size:
            next_offset = offset + event_count
        if next_offset is None:
            break
        if not isinstance(next_offset, int) or isinstance(next_offset, bool) or next_offset <= offset:
            raise RuntimeError(f'{league} invalid next offset {next_offset!r}')
        offset = next_offset
    return events, pages


# Keep the previous function name as a compatibility alias for scripts importing it.
def discover_football(league, week, token, utc_offset=-5, request=fetch_json):
    return discover_league(league, week, token, utc_offset, request)


def extract(event_id, listing, payload, timestamp):
    if not isinstance(payload, dict) or not isinstance(payload.get('community'), dict):
        raise NoCommunityData('Missing community data')
    info = payload.get('info') or listing
    evt_info = info.get('event_info') or listing.get('event_info') or {}
    community = payload['community']
    breakdowns = community.get('breakdowns') or {}
    market_data = {}
    for market, sides in MARKETS.items():
        block = breakdowns.get(market)
        if not block:
            market_data[market] = None
            continue
        out = {}
        for side in sides:
            source = block.get(side)
            if not isinstance(source, dict):
                raise ValueError(f'{market}.{side} absent')
            for field in ('bet_pct', 'handle_pct', 'bets', 'handle'):
                if not isinstance(source.get(field), (int, float)) or isinstance(source[field], bool):
                    raise ValueError(f'{market}.{side}.{field} invalid')
            if not (0 <= source['bet_pct'] <= 1 and 0 <= source['handle_pct'] <= 1):
                raise ValueError(f'{market}.{side}: fraction out of range')
            if source['bets'] < 0 or source['handle'] < 0:
                raise ValueError(f'{market}.{side}: negative count/handle')
            out[side] = {
                'label': source.get('label'),
                'bets': source['bets'],
                'handle': round(source['handle'], 2),
                'bet_pct': round(source['bet_pct'] * 100, 4),
                'money_pct': round(source['handle_pct'] * 100, 4)
            }
        if abs(sum(out[s]['bet_pct'] for s in sides) - 100) > .2 or abs(sum(out[s]['money_pct'] for s in sides) - 100) > .2:
            raise ValueError(f'{market}: percentages do not sum to 100')
        market_data[market] = out
    if not any(market_data.values()):
        raise NoCommunityData('No consensus market data')
    lg = canonical_league_code((evt_info.get('league') or {}).get('short') or (listing.get('event_info') or {}).get('league', {}).get('short'))
    return {
        'event_id': event_id, 'league': lg, 'start_time': info.get('start_time') or listing.get('start_time'),
        'status': info.get('status') or listing.get('status'),
        'home': (evt_info.get('home') or {}).get('full'), 'away': (evt_info.get('away') or {}).get('full'),
        'name': evt_info.get('full_name'), 'source': 'pikkit-community',
        'captured_at': timestamp, 'total_wagered': community.get('total_wagered'),
        'total_picks': community.get('num_picks'), 'markets': market_data
    }


def prior_event(root, event_id, listing, now):
    """Re-use only the same indexed matchup within the staging retention window."""
    info = listing.get('event_info') or {}
    league = canonical_league_code((info.get('league') or {}).get('short'))
    if not root or league not in DEFAULT_LEAGUES:
        return None
    slug = league.lower()
    try:
        index = json.loads((root / f'{slug}.json').read_text())
        if index.get('complete') is not True or index.get('league') != league:
            return None
        row = next(r for r in index['events'] if r.get('event_id') == event_id)
        game = json.loads(checked_detail(root, slug, row).read_text())
        capture, start = timestamp(game['captured_at']), timestamp(game['start_time'])
        if (not capture or not start or capture > now or min(start, capture) < now - RETENTION
                or capture != timestamp(row['captured_at']) or start != timestamp(row['start_time'])
                or start != timestamp(listing.get('start_time'))):
            return None
        for side in ('away', 'home'):
            name = (info.get(side) or {}).get('full')
            if name and name != game.get(side):
                return None
        return game
    except (OSError, ValueError, StopIteration, KeyError, TypeError, AttributeError):
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--start-date', default=os.getenv('START_DATE'))
    parser.add_argument('--days', type=int, default=int(os.getenv('DAYS_AHEAD', '7')),
                        help='Date window for non-football leagues; football uses its selected week')
    parser.add_argument('--leagues', default=os.getenv('LEAGUES', 'all'), help='all or comma-separated league codes e.g. NCAAB,NCAAFB,MLB,NBA,NFL,NHL (NCAAB is always included and sent to Pikkit as NCAAM)')
    parser.add_argument('--out', default='data')
    parser.add_argument('--previous', type=Path, help='Restored consensus snapshot for an isolated transport failure')
    parser.add_argument('--nfl-week', type=int, default=int(os.environ['NFL_WEEK']) if os.environ.get('NFL_WEEK') else None)
    parser.add_argument('--ncaafb-week', type=int, default=int(os.environ['NCAAFB_WEEK']) if os.environ.get('NCAAFB_WEEK') else None)
    parser.add_argument('--utc-offset', type=int, default=os.getenv('PIKKIT_UTC_OFFSET'))
    parser.add_argument('--delay', type=float, default=float(os.getenv('REQUEST_DELAY_SECONDS', '0.7')))
    parser.add_argument('--event-delay-min', type=float, default=float(os.getenv('EVENT_DELAY_MIN_SECONDS', '5')))
    parser.add_argument('--event-delay-max', type=float, default=float(os.getenv('EVENT_DELAY_MAX_SECONDS', '10')))
    args = parser.parse_args()
    token = os.getenv('PIKKIT_AUTH_TOKEN', '').strip()
    if not token:
        print('Missing PIKKIT_AUTH_TOKEN environment variable', file=sys.stderr)
        return 2
    if not 1 <= args.days <= 14 or args.delay < 0 or args.event_delay_min < 0 or args.event_delay_max < args.event_delay_min:
        parser.error('--days must be 1–14; delays must be nonnegative and event-delay-max must be at least event-delay-min')
    now = dt.datetime.now(dt.timezone.utc)
    start, utc_offset = schedule_clock(now, args.utc_offset, args.start_date)
    print(f'Pikkit schedule date={start}, UTC offset={utc_offset:+d}', flush=True)
    leagues_filter = None if args.leagues.lower() == 'all' else {
        canonical_league_code(value) for value in args.leagues.split(',') if value.strip()
    }
    captured_at = now.isoformat()
    all_events = {}
    requested_leagues = set(DEFAULT_LEAGUES) if leagues_filter is None else leagues_filter
    # Older Base44 dispatches may still send the six-sport list. Keep the
    # NCAAB feed enabled even when a caller passes an explicit legacy list.
    requested_leagues.add('NCAAB')
    for league in sorted(requested_leagues):
        if league in FOOTBALL_LEAGUES:
            override = args.nfl_week if league == 'NFL' else args.ncaafb_week
            try:
                selector = resolve_week(league, start, override)
            except ValueError:
                if override is not None:
                    raise
                print(f'{league}: outside configured football weeks for {start}, skipping league', flush=True)
                continue
            selectors = [selector]
        else:
            scan_days = min(args.days, SPORT_DAY_WINDOWS.get(league, args.days))
            selectors = [(start + dt.timedelta(days=i)).isoformat() for i in range(scan_days)]
        discovered = 0
        for selector in selectors:
            events, pages = discover_league(league, selector, token, utc_offset)
            discovered += len(events)
            all_events.update(events)
            print(f'{league} selector={selector}: {len(events)} games over {pages} league page(s)', flush=True)
            time.sleep(args.delay)
        if discovered == 0:
            print(f'{league}: no events for requested schedule; leaving previous feed untouched', flush=True)
    selected = all_events
    if not selected:
        print('No events discovered for selected leagues; not overwriting feeds', file=sys.stderr)
        return 1
    by_league = {}
    retry = {}

    def collect_event(event_id, listing):
        payload = fetch_json(f'/event/foryou/{event_id}', token)
        result = extract(event_id, listing, payload, captured_at)
        by_league.setdefault(result['league'] or 'UNKNOWN', []).append(result)

    for count, (event_id, listing) in enumerate(selected.items(), 1):
        try:
            collect_event(event_id, listing)
            print(f'[{count}/{len(selected)}] OK {event_id}', flush=True)
        except NoCommunityData as exc:
            listing_league = canonical_league_code(((listing.get('event_info') or {}).get('league') or {}).get('short')) or 'UNKNOWN'
            print(f'[{count}/{len(selected)}] SKIP {listing_league} {event_id}: {exc}', flush=True)
        except TransientSourceError as exc:
            retry[event_id] = listing
            print(f'[{count}/{len(selected)}] RETRY LATER {event_id}: {exc}', flush=True)
            if len(retry) > max(1, len(selected) // 20):
                raise RuntimeError('Widespread Pikkit event failures. Keeping the previous snapshot.') from exc
        if count < len(selected):
            delay = random.uniform(args.event_delay_min, args.event_delay_max)
            print(f'Waiting {delay:.1f}s before the next event scrape', flush=True)
            time.sleep(delay)
    # Retry the affected events after the rest of the slate, without re-fetching good games.
    pending = []
    for event_id, listing in retry.items():
        time.sleep(random.uniform(args.event_delay_min, args.event_delay_max))
        try:
            collect_event(event_id, listing)
            print(f'RETRY OK {event_id}', flush=True)
        except NoCommunityData:
            continue
        except TransientSourceError:
            pending.append((event_id, listing))
    if pending:
        if len(pending) > 1 or not by_league:
            raise RuntimeError('Pikkit refresh still incomplete. Keeping the previous snapshot.')
        event_id, listing = pending[0]
        prior = prior_event(args.previous, event_id, listing, now)
        if not prior:
            raise RuntimeError(f'No recent verified Pikkit fallback for {event_id}. Keeping the previous snapshot.')
        # The staging step keeps the indexed detail with its original timestamps.
        print(f"::warning::Pikkit event {event_id} still unavailable. Retaining {prior['captured_at']}.", flush=True)
    if not by_league:
        print('No usable community splits. Keeping the last published snapshot.', file=sys.stderr)
        return 1
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for lg, games in by_league.items():
        games.sort(key=lambda e: (e['start_time'] or '', e['event_id']))
        league_slug = lg.lower()
        if not re.fullmatch(r'[a-z0-9_-]+', league_slug):
            raise ValueError(f'Unsafe league code for output path: {lg!r}')
        event_index = []
        for game in games:
            event_id = str(game['event_id'])
            if not re.fullmatch(r'[A-Za-z0-9_-]+', event_id):
                raise ValueError(f'Unsafe event ID for output path: {event_id!r}')
            detail_path = f'events/{league_slug}/{event_id}.json'
            detail = {**game, 'generated_at': captured_at, 'complete': True}
            target = out_dir / detail_path
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(detail, separators=(',', ':'), ensure_ascii=False) + '\n')
            tmp.replace(target)
            event_index.append({
                key: game.get(key) for key in (
                    'event_id', 'league', 'start_time', 'status', 'home', 'away',
                    'name', 'source', 'captured_at'
                )
            } | {'detail_path': detail_path})
        index_doc = {
            'source': 'pikkit-community', 'generated_at': captured_at,
            'complete': True, 'league': lg, 'events_count': len(games),
            'events': event_index
        }
        target = out_dir / f'{league_slug}.json'
        tmp = target.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(index_doc, separators=(',', ':'), ensure_ascii=False) + '\n')
        tmp.replace(target)
        print(f'Wrote {target}: index for {len(games)} events and {len(games)} event files')
    return 0

if __name__ == '__main__':
    sys.exit(main())

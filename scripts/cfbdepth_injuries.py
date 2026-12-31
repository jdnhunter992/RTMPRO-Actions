#!/usr/bin/env python3
"""Read the CFBDepth team injury pages with Browserless and publish one snapshot.

Requires BROWSERLESS_TOKEN. Run with --out data/cfbdepth --workers 2.
Optional --teams selects individual team slugs for local diagnostics.
"""
import argparse
import concurrent.futures
import csv
import datetime as dt
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = 'https://cfbdepth.com'
BROWSERLESS = 'https://production-sfo.browserless.io/function'
BROWSER_CODE = pathlib.Path(__file__).with_name('cfbdepth_browserless.mjs').read_text(encoding='utf-8')
BATCH_SIZE = 4


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


class SourceUnavailable(RuntimeError):
    """A service-wide issue must not fan out to every team or change the published data."""


def browserless(context):
    token = os.getenv('BROWSERLESS_TOKEN', '').strip()
    if not token:
        raise RuntimeError('Configure the BROWSERLESS_TOKEN Actions secret for CFBDepth.')
    req = urllib.request.Request(
        BROWSERLESS + '?' + urllib.parse.urlencode({'token': token}),
        data=json.dumps({'code': BROWSER_CODE, 'context': context}).encode(),
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
    )
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=55) as response:
                body = json.load(response)
            if not isinstance(body, dict) or not isinstance(body.get('data', body), dict):
                raise ValueError('Unexpected response')
            return body.get('data', body)
        except urllib.error.HTTPError as exc:
            # Never log Browserless URLs, service bodies, or tokens.
            if exc.code in (400, 401, 402, 403, 404):
                raise RuntimeError(f'Browserless configuration or authorization failed (HTTP {exc.code}).') from None
            if exc.code == 429 or attempt:
                raise SourceUnavailable(f'Browserless unavailable (HTTP {exc.code}).') from None
        except (OSError, ValueError):
            if attempt:
                raise SourceUnavailable('Browserless returned no usable response.') from None
        time.sleep(3)


def validate_access(status):
    if status in (401, 403):
        raise SourceUnavailable(f'CFBDepth requires verified access (HTTP {status}).')
    if status == 429:
        raise SourceUnavailable('CFBDepth requested a pause (HTTP 429).')


def read_batch(teams):
    """A Browserless session can end early. Only advance past identified results."""
    pending = [{key: team[key] for key in ('slug', 'spreadsheetId', 'injuryReport')} for team in teams]
    reports = []
    while pending:
        batch = browserless({'teams': pending}).get('reports')
        if not isinstance(batch, list) or not batch or len(batch) > len(pending):
            raise SourceUnavailable('Browserless returned an invalid report batch.')
        for expected, report in zip(pending, batch):
            if not isinstance(report, dict) or report.get('slug') != expected['slug']:
                raise SourceUnavailable('Browserless returned an unexpected team.')
            validate_access(report.get('status'))
            reports.append(report)
        pending = pending[len(batch):]
    return reports


def read_report(team, report):
    if report.get('status') != 200 or not isinstance(report.get('payload'), dict):
        raise ValueError(f"Report unavailable (status {int(report.get('status') or 0)})")
    result = parse(report['payload'], team)
    result['page_url'] = result['source_url'] = BASE + '/' + team['slug'] + '/injury-status'
    return result


def number(value):
    try:
        n = float(str(value).replace(',', '').strip())
        return int(n) if n.is_integer() else n
    except (ValueError, TypeError):
        return None

def boolean(value):
    s = str(value).strip().lower()
    return True if s == 'true' else False if s == 'false' else None

def date(value):
    try:
        return dt.datetime.strptime(value, '%m/%d/%Y').date().isoformat()
    except (ValueError, TypeError):
        return None

def parse(payload, team):
    if payload.get('success') is not True or not isinstance(payload.get('rows'), list):
        raise ValueError('Invalid API response')
    rows = payload['rows']
    active, cleared, summary, headers = [], [], {}, {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Unexpected row format')
        cells = {k: str(v if v is not None else '').strip() for k, v in row.items()}
        if cells.get('Col1') == '#:':
            summary = {k: number(cells.get(c)) for k,c in [('reported_count','Col2'),('new_count','Col4'),('impact','Col6'),('impact_average','Col8'),('impact_rank','Col10')]}
        if cells.get('Col1', '').lower() == 'player name':
            headers = {v.rstrip(':').lower(): k for k,v in cells.items() if v}
            continue
        if not headers:
            continue
        def field(label):
            return cells.get(headers.get(label, ''), '')
        name, status = field('player name'), field('status')
        if not name or name == '0' or not status:
            continue
        record = dict(player=name, status=status, position=field('pos'), is_new=boolean(field('new')),
                      rating=number(field('rating')), impact=number(field('impact')),
                      update_date=date(field('update date')), update_date_raw=field('update date'),
                      notes=field('update notes'), lw_raw=field('lw'), injury_type=field('injury type'),
                      confirmed=boolean(field('confirmed')), return_timeframe=field('return timeframe'),
                      original_injury_date=date(field('original injury date')),
                      projected_return=date(field('projected return')), raw_columns=row)
        (cleared if status.lower() == 'cleared' else active).append(record)
    if not headers:
        raise ValueError('Missing player header: refusing to report empty injuries')
    warnings = []
    if summary.get('reported_count') is not None and summary['reported_count'] != len(active):
        warnings.append(f"Source reports {summary['reported_count']} injuries; found {len(active)} named active rows")
    return dict(team_slug=team['slug'], team_name=team['schoolName'], abbreviation=team.get('abbreviation'),
                conference=team.get('conference'), logo_url=team.get('logoUrl'), summary=summary,
                active=active, cleared_history=cleared, warnings=warnings,
                source_timestamp=payload.get('timestamp'), fetched_at=now())

def write(path, value):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)

def validate_registry(value):
    if isinstance(value, dict):
        value = value.get('teams') or value.get('CFB_TEAMS')
    if not isinstance(value, list) or not value:
        raise ValueError('Team registry is not a non-empty list')
    required = ('slug', 'schoolName', 'spreadsheetId', 'injuryReport')
    invalid = [i for i, team in enumerate(value) if not isinstance(team, dict) or any(not team.get(k) for k in required)]
    if invalid:
        raise ValueError(f'Team registry entries are missing required fields (first invalid index: {invalid[0]})')
    if any(
        not isinstance(team['slug'], str) or not re.fullmatch(r'[a-z0-9-]+', team['slug'])
        or not re.fullmatch(r'[A-Za-z0-9_-]+', str(team['spreadsheetId']))
        or not str(team['injuryReport']).isdigit() for team in value
    ) or len({team['slug'] for team in value}) != len(value):
        raise ValueError('Team registry contains duplicate or invalid mappings')
    return value

def parse_registry(text):
    # The endpoint has served both JSON and JavaScript assignment formats.
    try:
        return validate_registry(json.loads(text))
    except (json.JSONDecodeError, ValueError):
        pass

    patterns = (
        r'(?:window\.)?CFB_TEAMS\s*=\s*',
        r'(?:const|let|var)\s+(?:window\.)?CFB_TEAMS\s*=\s*',
        r'(?:window\.)?CFB_TEAM_CONFIG\s*=\s*',
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        try:
            value, _ = json.JSONDecoder().raw_decode(text[match.end():])
            return validate_registry(value)
        except (json.JSONDecodeError, ValueError):
            continue
    raise ValueError('Unrecognized CFBDepth team registry format')

def cached_registry(out):
    registry = validate_registry(json.loads((out / 'registry.json').read_text(encoding='utf-8')))
    if len(registry) < 100:
        raise ValueError('Incomplete cached team registry')
    return registry


def load_registry(out, previous_count):
    try:
        response = browserless({'registry': True})
        validate_access(response.get('status'))
        text = response.get('text')
        if response.get('status') != 200 or not isinstance(text, str):
            raise ValueError('Team registry unavailable')
        teams = parse_registry(text)
        if len(teams) < max(100, previous_count):
            raise ValueError('Incomplete team registry')
        return teams
    except ValueError:
        print('::warning::Using the previous team registry. Live registry was incomplete.')
        registry = cached_registry(out)
        if len(registry) < previous_count:
            raise ValueError('Cached team registry would drop reported schools')
        return registry


def previous_reports(out):
    path = out / 'injuries.json'
    if not path.is_file():
        return {}, False
    prior = json.loads(path.read_text(encoding='utf-8'))
    teams = prior.get('teams', [])
    reports = {t['team_slug']: t for t in teams
               if isinstance(t, dict) and t.get('team_slug') and t.get('fetched_at')
               and isinstance(t.get('active'), list) and isinstance(t.get('cleared_history'), list)}
    complete = (prior.get('complete') is True and len(reports) == len(teams)
                and len(reports) == prior.get('registry_team_count', len(teams)))
    return reports, complete


def refresh(selected, workers):
    fresh, failed = {}, {}

    def record(team, report):
        slug = team['slug']
        try:
            fresh[slug] = read_report(team, report)
            failed.pop(slug, None)
            print(f"OK {slug}: {len(fresh[slug]['active'])} active", flush=True)
        except ValueError as exc:
            failed[slug] = str(exc)
            print(f'Unavailable {slug}: {exc}', flush=True)

    # Confirm a real report before scheduling any large batch. Stop immediately
    # on access denials, but a malformed report may be specific to one school.
    for team in selected[:2]:
        record(team, read_batch([team])[0])
        if fresh:
            break
    if not fresh:
        raise SourceUnavailable('CFBDepth returned no usable reports on the initial probes.')

    remaining = [t for t in selected if t['slug'] not in fresh and t['slug'] not in failed]
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        def collect(teams):
            chunks = [teams[i:i+BATCH_SIZE] for i in range(0, len(teams), BATCH_SIZE)]
            # Limit in-flight work to one round. A blocked response cancels all later rounds.
            for i in range(0, len(chunks), workers):
                group = chunks[i:i+workers]
                for chunk, reports in zip(group, pool.map(read_batch, group)):
                    for team, report in zip(chunk, reports):
                        record(team, report)

        collect(remaining)
        if failed:
            print(f'Retrying {len(failed)} unavailable reports after the first pass', flush=True)
            time.sleep(5)
            collect([team for team in selected if team['slug'] in failed])
    return fresh, failed


def build_snapshot(registry, selected, prior, workers):
    fresh, failed = refresh(selected, workers)
    slugs = {team['slug'] for team in registry}
    reports = {slug: team for slug, team in prior.items() if slug in slugs}
    reports.update(fresh)
    errors = []
    for slug, error in sorted(failed.items()):
        errors.append({'team_slug': slug, 'error': error, 'using_last_known_data': slug in prior})
        if slug in prior:
            reports[slug] = {**prior[slug], 'data_stale': True, 'last_fetch_error': error}
    complete = slugs == reports.keys()
    if len(selected) == len(registry):
        if not complete:
            raise ValueError(f'Missing {len(slugs - reports.keys())} CFBDepth reports. Refusing an incomplete snapshot.')
        # Accept isolated stale rows only with a full, individually timestamped
        # snapshot. At least seven eighths of a full league must be fresh.
        if len(failed) > len(registry) // 8:
            raise SourceUnavailable(f'Widespread CFBDepth failure ({len(failed)}/{len(registry)} reports).')
    if errors:
        print(f'::warning::{len(errors)} CFBDepth reports could not be refreshed. Retained reports keep their original timestamps.')
    return dict(fetched_at=now(), complete=complete, registry_team_count=len(registry),
                requested_teams=len(selected), successful_teams=len(fresh), refreshed_teams=len(fresh),
                stale_teams=sum(bool(t.get('data_stale')) for t in reports.values()),
                errors=errors, teams=sorted(reports.values(), key=lambda t: t['team_slug']))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', default='cfbdepth-data')
    ap.add_argument('--teams', nargs='+', help='Team slugs; default all teams')
    ap.add_argument('--workers', type=int, default=2)
    args = ap.parse_args()
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    prior, prior_complete = previous_reports(out)
    registry = None
    try:
        registry = load_registry(out, len(prior) if prior_complete else 0)
        slugs = {team['slug'] for team in registry}
        if args.teams and set(args.teams) - slugs:
            ap.error('Unknown team slugs: ' + ', '.join(sorted(set(args.teams) - slugs)))
        selected = [team for team in registry if not args.teams or team['slug'] in args.teams]
        result = build_snapshot(registry, selected, prior, max(1, min(args.workers, 2)))
    except SourceUnavailable as exc:
        if not os.getenv('GITHUB_OUTPUT') or args.teams or not prior_complete:
            raise
        # A denied registry must not trigger more requests, even for cached team URLs.
        if registry is None:
            registry = cached_registry(out)
        if {team['slug'] for team in registry} != prior.keys():
            raise
        message = f'{exc} No new CFBDepth data. Keeping the previous complete snapshot.'
        print('::warning::' + message, flush=True)
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            print('ready=false', file=output)
        if os.getenv('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
                print('**CFBDepth refresh deferred** — ' + message, file=summary)
        return 0
    write(out / 'registry.json', registry)
    teams = result['teams']
    write(out / 'injuries.json', result)
    fields = ['team_slug','team_name','section','player','status','position','is_new','rating','impact','update_date','notes','lw_raw','injury_type','confirmed','return_timeframe','original_injury_date','projected_return']
    with (out / 'injuries.csv').open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore'); writer.writeheader()
        for t in teams:
            for section in ['active','cleared_history']:
                for r in t[section]:
                    writer.writerow(dict(r, team_slug=t['team_slug'], team_name=t['team_name'], section=section))
    print(f"CFBDepth: {result['refreshed_teams']}/{len(selected)} refreshed, {len(teams)} reports available.")
    if os.getenv('GITHUB_OUTPUT') and not args.teams:
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print('ready=true', file=output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

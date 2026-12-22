"""Stage verified Pikkit data, retaining recent games omitted on a partial refresh."""
import argparse
import datetime as dt
import json
from pathlib import Path
import re
import shutil

# Cover the entire previous slate, including late starts, without growing the
# snapshot indefinitely or keeping long-stale pregame data on future games.
RETENTION = dt.timedelta(hours=36)


def timestamp(value):
    if not value:
        return None
    try:
        instant = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return instant if instant.tzinfo else None
    except (ValueError, AttributeError):
        return None


def checked_detail(root, slug, row):
    event_id = row.get('event_id')
    if not isinstance(event_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', event_id):
        raise ValueError(f'Invalid event ID in {slug}')
    path = f'events/{slug}/{event_id}.json'
    if row.get('detail_path') != path:
        raise ValueError(f'Invalid detail_path for {event_id}')
    detail = json.loads((root / path).read_text())
    if (detail.get('complete') is not True or detail.get('event_id') != event_id
            or detail.get('league', '').lower() != slug or not any((detail.get('markets') or {}).values())):
        raise ValueError(f'Invalid event detail file: {path}')
    return root / path


def stage(source, destination):
    indexes = sorted(source.glob('*.json'))
    if not indexes:
        raise ValueError('Collector produced no sport indexes')
    destination.mkdir(parents=True, exist_ok=True)
    for index in indexes:
        doc = json.loads(index.read_text())
        slug = index.stem
        now = timestamp(doc.get('generated_at'))
        rows = doc.get('events')
        if (not re.fullmatch(r'[a-z0-9_-]+', slug) or doc.get('league', '').lower() != slug
                or doc.get('complete') is not True or not isinstance(rows, list)
                or now is None or doc.get('events_count') != len(rows)):
            raise ValueError(f'Invalid sport index: {index}')
        if not rows:
            print(f'{slug}: no new splits, leaving the previous index and details untouched')
            continue

        target = destination / index.name
        folder = destination / 'events' / slug
        incoming = {row['event_id']: checked_detail(source, slug, row) for row in rows}
        if len(incoming) != len(rows):
            raise ValueError(f'Duplicate event ID in {index}')
        keep = set(incoming)
        if target.exists():
            previous = json.loads(target.read_text())
            for row in previous.get('events', []):
                if row.get('event_id') in keep:
                    continue
                kickoff = timestamp(row.get('start_time'))
                capture = timestamp(row.get('captured_at'))
                if not kickoff or not capture or min(kickoff, capture) < now - RETENTION:
                    continue
                # Keep the original capture time and detail intact. Never label
                # an older event with this run's timestamp.
                try:
                    checked_detail(destination, slug, row)
                except (OSError, ValueError) as exc:
                    print(f'{slug}: ignoring invalid prior detail: {exc}')
                    continue
                rows.append(row)
                keep.add(row['event_id'])

        folder.mkdir(parents=True, exist_ok=True)
        for path in incoming.values():
            shutil.copy2(path, folder / path.name)
        rows.sort(key=lambda row: (row.get('start_time') or '', row['event_id']))
        doc['events_count'] = len(rows)
        target.write_text(json.dumps(doc, separators=(',', ':'), ensure_ascii=False) + '\n')
        for old in folder.glob('*.json'):
            if old.stem not in keep:
                old.unlink()
        print(f'{slug}: {len(incoming)} fresh, {len(keep) - len(incoming)} retained, {len(keep)} total')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    stage(args.source, args.destination)

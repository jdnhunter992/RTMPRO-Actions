// NHL reports require a season range and a JSON sort. Team filters are
// applied only after all pages are loaded. Tie breakers keep pagination stable.
export function nhlReportUrl(path: string, seasonId: number | string, start: number, sort: string, kind: 'game' | 'team' | 'player') {
  const game = kind === 'game';
  const keys = game ? ['gameId', 'teamId'] : [kind === 'team' ? 'franchiseId' : 'playerId'];
  const url = new URL('https://api.nhle.com/stats/rest/en/' + path);
  url.search = new URLSearchParams({
    isAggregate: String(!game), isGame: String(game), start: String(start), limit: '100',
    sort: JSON.stringify([{ property: sort, direction: 'DESC' }, ...keys.map(property => ({ property, direction: 'ASC' }))]),
    cayenneExp: `gameTypeId=2 and seasonId<=${seasonId} and seasonId>=${seasonId}`,
  }).toString();
  return url;
}

export async function nhlGameReport(report: string, seasonId: number, getJson: (url: URL) => Promise<any>) {
  const page = (start: number) => getJson(nhlReportUrl('team/' + report, seasonId, start, 'gameDate', 'game'));
  const first = await page(0);
  const total = Number(first?.total);
  if (!Array.isArray(first?.data) || !Number.isInteger(total) || total < 0 || total > 5000) {
    throw new Error('Invalid NHL game report for ' + report);
  }
  const rows: any[] = first.data.slice();
  for (let start = 100; start < total; start += 100) {
    const next = await page(start);
    if (!Array.isArray(next?.data) || Number(next.total) !== total) throw new Error('NHL game report changed during pagination for ' + report);
    rows.push(...next.data);
  }
  const ids = new Set(rows.filter(r => r?.gameId && r?.teamId).map(r => r.gameId + ':' + r.teamId));
  if (rows.length !== total || ids.size !== total) throw new Error('Incomplete NHL game report for ' + report);
  return rows;
}

// Resolve provider names with the app's ESPN identity crosswalk. Ambiguity fails closed.
import { readFileSync, writeFileSync } from 'node:fs';
const read = path => readFileSync(path, 'utf8');
const root = 'app-model/src/lib';
const source = read(`${root}/ncaabTeamIdentity.js`);
const alias = "import NCAAB_TEAMRANKINGS_ALIAS_IDS from '@/lib/ncaabTeamRankingsAliases.json';";
if (!source.includes(alias)) throw new Error('CBB identity import changed');
const moduleSource = source.replace(alias, `const NCAAB_TEAMRANKINGS_ALIAS_IDS = ${read(`${root}/ncaabTeamRankingsAliases.json`)};`);
const { ncaabTeamIdentity } = await import('data:text/javascript;base64,' + Buffer.from(moduleSource).toString('base64'));
const board = JSON.parse(read(process.argv[2]));
const state = JSON.parse(read(process.argv[3]));
const ids = new Set((process.env.ALERT_IDS || '').split(',').filter(Boolean));
const matches = {};
for (const row of Object.values(state.markets)) {
  if (!ids.has(row.alert_id) || row.sport !== 'ncaab' || row.market !== 'total') continue;
  const away = ncaabTeamIdentity(row.away_team), home = ncaabTeamIdentity(row.home_team);
  if (!/^\d+$/.test(away) || !/^\d+$/.test(home) || away === home) continue;
  const candidates = Object.values(board.games).filter(g =>
    String(g.away_id) === away && String(g.home_id) === home &&
    Math.abs(Date.parse(g.tipoff) - Date.parse(row.start_time)) <= 15 * 60 * 1000);
  if (candidates.length === 1) matches[row.alert_id] = candidates[0].game_id;
}
writeFileSync(process.argv[4], JSON.stringify(matches));

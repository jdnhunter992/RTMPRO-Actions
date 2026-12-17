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
const receipt = state.cbb_receipt;
if (!receipt?.id || receipt.id !== process.env.CBB_RECEIPT_ID)
  throw new Error('CBB dispatch does not match the published snapshot');
const aliases = Object.create(null);
const matches = Object.create(null);
const events = Object.create(null);
for (const event of receipt.data.poll.events) {
  for (const team of [event.away_team, event.home_team]) {
    const id = ncaabTeamIdentity(team);
    if (typeof team === 'string' && !/^\d+$/.test(team) && /^[1-9]\d*$/.test(id)) {
      aliases[team] = Number(id);
    }
  }
}
for (const row of receipt.data.poll.events) {
  if (!row?.id) continue;
  const away = aliases[row.away_team], home = aliases[row.home_team];
  if (!away || !home || away === home) continue;
  const candidates = Object.values((board.cbbModel ?? board).games).filter(g =>
    ((g.away_id === away && g.home_id === home) ||
      (g.away_id === home && g.home_id === away)) &&
    Math.abs(Date.parse(g.tipoff) - Date.parse(row.commence_time)) <= 15 * 60 * 1000);
  if (candidates.length === 1) events[row.id] = candidates[0].game_id;
}
for (const aid of receipt.data.new_ids) {
  const row = state.markets[aid];
  if (row?.sport === 'ncaab' && row.period === 'full_game' && events[row.event_id])
    matches[aid] = events[row.event_id];
}
writeFileSync(process.argv[4], JSON.stringify({ aliases, matches, events }));

// Resolve provider names with the app's ESPN identity crosswalk. Ambiguity fails closed.
import { readFileSync, writeFileSync } from 'node:fs';
const read = path => readFileSync(path, 'utf8');
const root = 'app-model/src/lib';
const source = read(`${root}/ncaabTeamIdentity.js`);
const alias = "import NCAAB_TEAMRANKINGS_ALIAS_IDS from '@/lib/ncaabTeamRankingsAliases.json';";
if (!source.includes(alias)) throw new Error('CBB identity import changed');
const moduleSource = source.replace(alias, `const NCAAB_TEAMRANKINGS_ALIAS_IDS = ${read(`${root}/ncaabTeamRankingsAliases.json`)};`);
const { ncaabTeamIdentity } = await import('data:text/javascript;base64,' + Buffer.from(moduleSource).toString('base64'));
const ids = Object.create(null);
for (const name of JSON.parse(readFileSync(0,'utf8'))) {
  const id = ncaabTeamIdentity(name);
  if (typeof name === 'string' && !/^\d+$/.test(name) && /^[1-9]\d*$/.test(id)) ids[name] = Number(id);
}
process.stdout.write(JSON.stringify(ids));

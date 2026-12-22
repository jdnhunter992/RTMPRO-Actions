import { selectNbaPlay, notificationText } from './opening_model_adapter.mjs';

const root = Deno.cwd();
const app = `${root}/app-model`;
const temp = await Deno.makeTempDir();
const read = (path: string) => Deno.readTextFile(path);
const write = (name: string, content: string) => Deno.writeTextFile(`${temp}/${name}`, content);
const moduleAt = (name: string) => import(`file://${temp}/${name}`);
const modelSource = await read(`${app}/src/lib/nbaModel.js`);
const alias = "from '@/lib/nbaTeams'";
if (!modelSource.includes(alias)) throw new Error('NBA model import changed; update adapter');
await write('nbaModel.js', modelSource.replace(alias, "from './nbaTeams.js'"));
await write('nbaTeams.js', await read(`${app}/src/lib/nbaTeams.js`));
await write('package.json', '{"type":"module"}');
for (const name of ['fetchNBAStats', 'fetchNBAInjuries', 'fetchNBAPlayerAdvanced']) {
  // The browser handlers authenticate Base44 users. Offline alerts use
  // the shared implementation directly and never invoke the web endpoints.
  // Keep the old checkout readable while the two repos roll forward.
  try {
    const shared = await read(`${app}/base44/shared/nba/${name}.ts`);
    await write(`${name}.ts`, shared);
    continue;
  } catch (error) {
    if (!(error instanceof Deno.errors.NotFound)) throw error;
  }
  const source = await read(`${app}/base44/functions/${name}/entry.ts`);
  if (source.split('Deno.serve(').length !== 2) throw new Error(`${name} handler changed`);
  await write(`${name}.ts`, source.replace('Deno.serve(', 'export default ('));
}
const { calculateNbaModel, NBA_SHEET_MODEL_VERSION } = await moduleAt('nbaModel.js');
const { normalizeNbaAbbr, getNbaTeam } = await moduleAt('nbaTeams.js');
const handlers: Record<string, any> = {};
for (const name of ['fetchNBAStats', 'fetchNBAInjuries', 'fetchNBAPlayerAdvanced']) {
  handlers[name] = (await moduleAt(`${name}.ts`)).default;
}
async function invoke(name: string, body: unknown) {
  const response = await handlers[name](new Request('http://localhost/', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  }));
  const data = await response.json();
  if (!response.ok || data.success === false || data.error) throw new Error(`${name} unavailable`);
  return data;
}
async function push(message: string, title: string) {
  const token = Deno.env.get('PUSHOVER_APP_TOKEN');
  const user = Deno.env.get('PUSHOVER_USER_KEY');
  if (!token || !user) throw new Error('Pushover secrets are missing');
  const response = await fetch('https://api.pushover.net/1/messages.json', {
    method: 'POST', body: new URLSearchParams({ token, user, title, message }),
    signal: AbortSignal.timeout(20000),
  });
  const data = await response.json();
  if (!response.ok || data.status !== 1) throw new Error(`Pushover rejected notification (HTTP ${response.status})`);
}
const state = JSON.parse(await read('snapshot/opening-market-alerts/v1/state.json'));
const requested = new Set((Deno.env.get('ALERT_IDS') || '').split(',').filter(Boolean));
if (!requested.size || [...requested].some(id => !/^[a-f0-9]{32}$/.test(id))) throw new Error('Invalid alert IDs');
const rows = Object.values(state.markets).filter((r: any) => requested.has(r.alert_id)) as any[];
if (rows.length !== requested.size) throw new Error('Some opening markets are missing from snapshot');
const results: any[] = [];
const playerCache = new Map<number, any>();
const overrides = JSON.parse(Deno.env.get('NBA_MODEL_THRESHOLDS_JSON') || '{}');
const allowedThresholds = new Set(['spreadEdgeMin', 'spreadEdgeMax', 'totalEdgeMin',
  'totalEdgeMax', 'moneylineMinimumOdds', 'moneylineWinMargin']);
if (!overrides || Array.isArray(overrides) || typeof overrides !== 'object' ||
    Object.entries(overrides).some(([key, value]) => !allowedThresholds.has(key) || !Number.isFinite(value))) {
  throw new Error('Invalid NBA_MODEL_THRESHOLDS_JSON');
}
let failed = false;
for (const row of rows) {
  if (row.sport !== 'nba' || Date.parse(row.start_time) <= Date.now()) continue;
  try {
    const awayAbbr = normalizeNbaAbbr(row.away_team);
    const homeAbbr = normalizeNbaAbbr(row.home_team);
    const validTeams = new Set((await import(`file://${temp}/nbaTeams.js`)).NBA_TREND_TEAM_ABBRS);
    if (!validTeams.has(awayAbbr) || !validTeams.has(homeAbbr) || awayAbbr === homeAbbr) throw new Error('Unrecognized NBA teams');
    const parts = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date(row.start_time));
    const part = (type: string) => parts.find(p => p.type === type)?.value;
    const date = `${part('year')}-${part('month')}-${part('day')}`;
    const [year, month, day] = date.split('-').map(Number);
    if (!year || !month || !day) throw new Error('Invalid game date');
    if (month === 10 && day < 20) throw new Error('Preseason requires explicit season type');
    const season = month >= 7 ? year + 1 : year;
    const game = { id: row.event_id, date, away: getNbaTeam(awayAbbr), home: getNbaTeam(homeAbbr) };
    const stats = await invoke('fetchNBAStats', { season, seasonType: 'Regular Season', gameDate: date,
      awayTeam: row.away_team, homeTeam: row.home_team, awayTeamAbbr: awayAbbr, homeTeamAbbr: homeAbbr,
      recentGameLimit: 15, h2hLimit: 10, excludeGameId: String(row.event_id) });
    const injuries = await invoke('fetchNBAInjuries', { mode: 'game', gameId: String(row.event_id),
      gameDate: date, awayTeam: row.away_team, homeTeam: row.home_team, awayTeamAbbr: awayAbbr,
      homeTeamAbbr: homeAbbr, gameKey: [date, awayAbbr, homeAbbr].join('|'), noCache: true });
    if (!injuries.source || !injuries.away || !injuries.home) throw new Error('Incomplete injury report');
    if (!playerCache.has(season)) {
      const data = await invoke('fetchNBAPlayerAdvanced', { season: season - 1, seasonType: 'Regular Season',
        perMode: 'PerGame', minGames: 0, includeBasketballReferenceBpm: false, noCache: false });
      if (!Array.isArray(data.players)) throw new Error('Incomplete player metrics');
      playerCache.set(season, data.players);
    }
    const odds: any = {};
    if (row.market === 'spread') Object.assign(odds, {
      awaySpread: row.quote.away.line, homeSpread: row.quote.home.line,
      awaySpreadOdds: row.quote.away.price, homeSpreadOdds: row.quote.home.price });
    if (row.market === 'total') Object.assign(odds, { total: row.quote.over.line,
      overOdds: row.quote.over.price, underOdds: row.quote.under.price });
    if (row.market === 'moneyline') Object.assign(odds, { awayML: row.quote.away.price, homeML: row.quote.home.price });
    const result = calculateNbaModel({ game, stats, odds, injuries, thresholds: overrides,
      playerMetrics: playerCache.get(season), playMarkets: 'all' });
    if (!result) throw new Error('NBA model rejected inputs');
    if (result.inputSources?.playerMetricsWarning || result.inputSources?.injuryReportStatus !== 'loaded')
      throw new Error('NBA model inputs need review');
    const play = selectNbaPlay(row, result);
    const record = { alert_id: row.alert_id, event_id: row.event_id, model_version: NBA_SHEET_MODEL_VERSION,
      model_commit: Deno.env.get('MODEL_COMMIT'), evaluated_at: new Date().toISOString(),
      opening_market: row, projected_away: result.projectedAwayScore, projected_home: result.projectedHomeScore,
      play, notification: 'none' };
    results.push(record);
    if (play) {
      await push(notificationText(row, result, play), 'RTM PRO NBA opening market');
      record.notification = 'sent';
    }
  } catch (error) {
    failed = true;
    results.push({ alert_id: row.alert_id, error: error instanceof Error ? error.message : 'Evaluation failed' });
    console.error(`Market ${row.alert_id}: evaluation or delivery failed`);
  }
}
await Deno.mkdir('model-results', { recursive: true });
await Deno.writeTextFile('model-results/results.json', JSON.stringify(results, null, 2));
console.log(`Evaluated ${results.length} markets`);
if (failed) Deno.exit(1);

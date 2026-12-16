// Pure market selection. Model scores and rules come from RTM PRO's own model.
export function selectNbaPlay(market, result) {
  if (!result || !market?.quote) return null;
  let side, play, line = null;
  if (market.market === 'spread') {
    play = result.spreadPlay;
    if (!play) return null;
    side = play.team === result.home?.abbr ? 'home' :
      play.team === result.away?.abbr ? 'away' : null;
    line = side && market.quote[side]?.line;
  } else if (market.market === 'total') {
    play = result.totalPlay;
    if (!play) return null;
    side = String(play.side).toLowerCase();
    if (!['over', 'under'].includes(side)) return null;
    line = market.quote[side]?.line;
  } else if (market.market === 'moneyline') {
    play = result.moneylinePlay;
    if (!play) return null;
    side = play.team === result.home?.abbr ? 'home' :
      play.team === result.away?.abbr ? 'away' : null;
  } else return null;
  const odds = market.quote[side]?.price;
  if (!side || !Number.isFinite(odds) || Math.abs(odds) < 100 ||
      (market.market !== 'moneyline' && !Number.isFinite(line))) return null;
  return { side, line, odds, label: play.label, edge: play.edge ?? null };
}

export function notificationText(market, result, play) {
  const score = `${result.away?.abbr} ${result.projectedAwayScore} – ${result.home?.abbr} ${result.projectedHomeScore}`;
  const odds = play.odds > 0 ? `+${play.odds}` : String(play.odds);
  return [
    `${market.away_team} at ${market.home_team}`,
    `${play.label} (${odds}) · ${market.bookmaker_title || market.bookmaker}`,
    `Model: ${score}`,
    ...(play.edge == null ? [] : [`Edge: ${play.edge} points`]),
    `First seen: ${market.first_observed_at}`,
  ].join('\n');
}

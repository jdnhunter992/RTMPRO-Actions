import test from 'node:test';
import assert from 'node:assert/strict';
import { selectNbaPlay, notificationText } from '../scripts/opening_model_adapter.mjs';

const result = { away: { abbr: 'BOS' }, home: { abbr: 'NYK' },
  projectedAwayScore: 110, projectedHomeScore: 105,
  spreadPlay: { team: 'BOS', label: 'BOS +2.5', edge: 7.5 },
  totalPlay: { side: 'Under', label: 'Under 220', edge: 5 },
  moneylinePlay: { team: 'BOS', label: 'BOS ML +110' } };
test('selects the actual book side and price', () => {
  const market = { market: 'spread', quote: { away: { line: 2.5, price: -110 }, home: { line: -2.5, price: -110 } } };
  assert.equal(selectNbaPlay(market, result).side, 'away');
  assert.equal(selectNbaPlay(market, result).line, 2.5);
  assert.equal(selectNbaPlay({ ...market, quote: {} }, result), null);
});
test('only sends model-approved plays', () => {
  const market = { market: 'total', quote: { under: { line: 220, price: -105 } }, away_team: 'Boston', home_team: 'New York' };
  assert.equal(selectNbaPlay(market, { ...result, totalPlay: null }), null);
  const play = selectNbaPlay(market, result);
  assert.equal(play.side, 'under');
  assert.match(notificationText(market, result, play), /Under 220 \(-105\)/);
});

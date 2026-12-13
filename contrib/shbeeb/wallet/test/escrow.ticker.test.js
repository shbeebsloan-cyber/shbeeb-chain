// Trade history and 24h ticker, from the escrow's stored orders (no chains needed).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { Escrow } from '../src/escrow.js';

const NOW = 1_800_000_000;
const ord = (id, gives, want, gets, get, status, closedAt) => ({ id, gives, want: String(want), gets, get: String(get), status, closedAt,
  created: closedAt - 100, hours: 24, expires: closedAt + 86_400, deposit: { coin: gives, address: 'x' }, take: null });
function fake(orders) {
  const e = Object.create(Escrow.prototype);
  Object.assign(e, { s: { orders: Object.fromEntries(orders.map(o => [o.id, o])), takes: {}, payouts: {} }, o: {}, now: () => NOW });
  return e;
}

test('trades: filled orders only, newest first, taker side', () => {
  const e = fake([
    ord('a', 'ltc', 1e8, 'btc', 2e6, 'done', NOW - 3600),        // ask: 1 LTC for 0.02 BTC, taker bought
    ord('b', 'btc', 3e6, 'ltc', 1e8, 'done', NOW - 60),          // bid: 0.03 BTC for 1 LTC, taker sold
    ord('c', 'ltc', 1e8, 'btc', 9e6, 'open', NOW),               // still open
    ord('d', 'ltc', 1e8, 'btc', 1e6, 'done', NOW - 2 * 86_400),  // two days ago
  ]);
  const t = e.trades('ltc/btc');
  assert.deepEqual(t.map(x => [x.id, x.side, x.price]), [['b', 'sell', 0.03], ['a', 'buy', 0.02], ['d', 'buy', 0.01]]);
  assert.equal(e.trades('shbc/btc').length, 0);
  assert.equal(e.trades('ltc/btc', 1).length, 1);
});

test('ticker: last, change vs 24h ago, high, low, volume, book', () => {
  const e = fake([
    ord('a', 'ltc', 1e8, 'btc', 2e6, 'done', NOW - 3600),
    ord('b', 'btc', 3e6, 'ltc', 1e8, 'done', NOW - 60),
    ord('d', 'ltc', 1e8, 'btc', 1e6, 'done', NOW - 2 * 86_400),
    ord('c', 'ltc', 1e8, 'btc', 9e6, 'open', NOW),
  ]);
  const k = e.ticker('ltc/btc');
  assert.equal(k.last, 0.03); assert.equal(k.change, 200); assert.equal(k.high, 0.03); assert.equal(k.low, 0.02);
  assert.equal(k.volume_base, String(2e8)); assert.equal(k.volume_quote, String(5e6)); assert.equal(k.trades, 2);
  assert.equal(k.best_ask, 0.09); assert.equal(k.best_bid, null);
  const empty = e.ticker('shbc/btc');
  assert.equal(empty.last, null); assert.equal(empty.change, null); assert.equal(empty.volume_base, '0');
});

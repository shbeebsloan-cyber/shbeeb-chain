// The SHBC price estimate: trades, a two-sided book and mining cost combined; the book's bounds; dust and outliers.
import test from 'node:test';
import assert from 'node:assert/strict';
import { estimateShbcUsd, miningCostUsd, REPORTED_TRADES, MODEL, escrowTrades, escrowOffers } from '../src/price.js';

const prices = { btc: { usd: 50000 }, pol: { usd: 0.06 }, ltc: { usd: 36 } };
const now = REPORTED_TRADES[0].time + 3600;                            // an hour after the reported trade
const lastTrade = 0.00004018 / 1000 * 50000;                           // $0.002009
const near = (x, y, rel) => assert.ok(Math.abs(x / y - 1) <= rel, `${x} vs ${y}`);
const net = { hashps: 15.9e6, subsidy: 10e8, training_share: 0.25, spacing: 120 };
const offer = (side, chain, shbc, other, extra = {}) => ({ side, chain, shbc: shbc * 1e8, other, expires: now + 86400, ...extra });

test('only the reported trade: its price, high confidence', () => {
  const e = estimateShbcUsd({ prices, now });
  near(e.usd, lastTrade, 1e-9);
  assert.equal(e.confidence, 'high');
  assert.ok(e.low < e.usd && e.usd < e.high);
  assert.deepEqual(e.parts.map(p => p.name), ['Recent trades']);
});

test('mining cost: hash rate, efficiency and power price over the miners\' SHBC per second', () => {
  const usdPerSec = 15.9e6 / MODEL.hashesPerJoule * MODEL.usdPerKwh / 3.6e6;
  near(miningCostUsd(net), usdPerSec / (7.5 / 120), 1e-12);
  assert.equal(miningCostUsd(null), null);
});

test('mining cost pulls the estimate a little, the trade dominates', () => {
  const e = estimateShbcUsd({ prices, network: net, now });
  const cost = miningCostUsd(net);
  assert.ok(Math.min(cost, lastTrade) <= e.usd && e.usd <= Math.max(cost, lastTrade));
  assert.ok(e.parts[0].share > 0.9, 'trades carry most of the weight');
});

test('a cheap offer is a ceiling; a one-sided book sets no price by itself', () => {
  // 100 SHBC at 0.000000015 BTC each = $0.00075 each, $75 in all
  const e = estimateShbcUsd({ prices, now, offers: [offer(0, 'btc', 100000, 150000)] });
  near(e.usd, 0.00075, 1e-9);
  assert.ok(e.bounds.clamped);
  assert.ok(!e.parts.some(p => p.name === 'Order book'));
});

test('a pricey ask alone changes nothing', () => {
  const e = estimateShbcUsd({ prices, now, offers: [offer(0, 'btc', 2000, 20000)] });   // $0.005 ask, above the trade
  near(e.usd, lastTrade, 1e-9);
  assert.equal(e.bounds.clamped, false);
});

test('dust offers are ignored', () => {
  const e = estimateShbcUsd({ prices, now, offers: [offer(1, 'btc', 1, 1000)] });          // a $0.50 bid at $0.50/SHBC
  near(e.usd, lastTrade, 1e-9);
  assert.equal(e.bounds.floor, null);
});

test('a two-sided book adds the size-weighted micro-price', () => {
  // bid $0.0018 x 20,000 SHBC ($36), ask $0.0022 x 15,000 SHBC ($33)
  const offers = [offer(1, 'btc', 20000, 72000), offer(0, 'btc', 15000, 66000)];
  const e = estimateShbcUsd({ prices, now, offers });
  const book = e.parts.find(p => p.name === 'Order book');
  near(book.usd, (0.0022 * 36 + 0.0018 * 33) / 69, 1e-9);                // leans toward the bigger side's opposite
  assert.ok(e.usd >= 0.0018 && e.usd <= 0.0022);
});

test('a crossed book (bid above ask) gives no book price', () => {
  const offers = [offer(1, 'btc', 10000, 40000), offer(0, 'btc', 10000, 30000)];
  const e = estimateShbcUsd({ prices, now, offers });
  assert.ok(!e.parts.some(p => p.name === 'Order book'));
});

test('recent on-chain trades outweigh an old one; an outlier is dropped', () => {
  const t = (usd, daysAgo, shbc = 10000) => ({ chain: 'pol', shbc: shbc * 1e8, other: Math.round(usd / 0.06 * shbc * 1e9), time: now - daysAgo * 86400 });
  const trades = [t(0.003, 0), t(0.0031, 0.5), t(0.0029, 1), t(5, 0.2)];
  const e = estimateShbcUsd({ prices, now, trades });
  assert.equal(e.parts[0].detail.startsWith('4 trades'), true);          // 3 on-chain + the reported one, outlier gone
  assert.ok(e.usd > lastTrade && e.usd < 0.0031);
});

test('one odd trade can\'t move the price, however much was paid per coin', () => {
  const t = (usd, shbc) => ({ chain: 'ltc', shbc: shbc * 1e8, other: Math.round(usd / 36 * shbc * 1e8), time: now - 600 });
  const base = [t(0.003, 2500), t(0.0028, 2500), t(0.0031, 1000)];
  const e0 = estimateShbcUsd({ prices, now, trades: base });
  for (const odd of [t(40, 1), t(1.6, 1), t(0.00001, 5)]) {               // 1 SHBC for 1 LTC; $1.60; a near-giveaway
    const e = estimateShbcUsd({ prices, now, trades: [...base, odd] });
    near(e.usd, e0.usd, 0.02);
  }
});

test('no single trade outweighs all the others together', () => {
  const t = (usd, shbc) => ({ chain: 'ltc', shbc: shbc * 1e8, other: Math.round(usd / 36 * shbc * 1e8), time: now - 600 });
  // a 1,000,000-SHBC trade at $0.01 against two 1,000-SHBC trades at $0.003 ($3 each): the big one doesn't decide alone
  const e = estimateShbcUsd({ prices, now: now + 30 * 86400, trades: [t(0.01, 1e6), t(0.003, 1000), t(0.003, 1000)].map(x => ({ ...x, time: now + 30 * 86400 - 60 })) });
  assert.ok(e.usd < 0.01 * 0.999, `${e.usd}`);
});

test('a small order (under $25) neither bounds the price nor counts as the book', () => {
  const e = estimateShbcUsd({ prices, now, offers: [offer(1, 'btc', 795, 2000)] });      // a $0.80 bid at $0.0013... no: priced
  const big = estimateShbcUsd({ prices, now, offers: [offer(1, 'ltc', 795, 15000000)] }); // 795 SHBC for 0.15 LTC = $5.40
  near(e.usd, lastTrade, 1e-9); near(big.usd, lastTrade, 1e-9);
  assert.equal(big.bounds.floor, null);
});

test('escrow fills and orders, either way round, become trades and offers', () => {
  const tr = escrowTrades([
    { market: 'shbc/ltc', base_amount: '500000000', quote_amount: '1000000', time: 5 },
    { market: 'usdt/shbc', base_amount: '1000000', quote_amount: '30000000000', time: 6 },
    { market: 'btc/ltc', base_amount: '1', quote_amount: '1', time: 7 }]);
  assert.deepEqual(tr.map(({ chain, shbc, other, time }) => [chain, shbc, other, time]), [['ltc', 5e8, 1e6, 5], ['usdt', 3e10, 1e6, 6]]);
  const of = escrowOffers([
    { status: 'open', side: 1, coin: 'ltc', shbc: '79500000000', other: '15000000', expires: 9 },
    { status: 'done', side: 0, coin: 'ltc', shbc: '1', other: '1', expires: 9 },
    { status: 'open', market: 'btc/ltc', expires: 9 }]);
  assert.deepEqual(of.map(({ side, chain, shbc, other }) => [side, chain, shbc, other]), [[1, 'ltc', 79500000000, 15000000]]);
});

test('without any data there is no estimate', () => {
  assert.equal(estimateShbcUsd({ prices: {}, now }), null);
});

test('fills under $2 do not count toward the price, however cheap', () => {
  const t = (usd, shbc, ago) => ({ chain: 'ltc', shbc: shbc * 1e8, other: Math.round(usd / 36 * shbc * 1e8), time: now - ago });
  const base = [t(0.01, 500, 3600), t(0.01, 400, 1800)];
  const e0 = estimateShbcUsd({ prices, now, trades: base });
  const dump = estimateShbcUsd({ prices, now, trades: [...base, t(0.00001, 100000, 60), t(0.00001, 1000, 30)] });
  near(dump.usd, e0.usd, 1e-9);
  const real = estimateShbcUsd({ prices, now, trades: [...base, t(0.005, 2000, 60), t(0.005, 1500, 30)] });
  assert.ok(real.usd < 0.008, `${real.usd}`);
});

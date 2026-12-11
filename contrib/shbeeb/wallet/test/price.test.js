// The SHBC price estimate: trades, a two-sided book and mining cost combined; the book's bounds; dust and outliers.
import test from 'node:test';
import assert from 'node:assert/strict';
import { estimateShbcUsd, miningCostUsd, REPORTED_TRADES, MODEL } from '../src/price.js';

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
  // bid $0.0018 x 10,000 SHBC ($18), ask $0.0022 x 5,000 SHBC ($11)
  const offers = [offer(1, 'btc', 10000, 36000), offer(0, 'btc', 5000, 22000)];
  const e = estimateShbcUsd({ prices, now, offers });
  const book = e.parts.find(p => p.name === 'Order book');
  near(book.usd, (0.0022 * 18 + 0.0018 * 11) / 29, 1e-9);                // leans toward the bigger side's opposite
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

test('without any data there is no estimate', () => {
  assert.equal(estimateShbcUsd({ prices: {}, now }), null);
});

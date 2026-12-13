// An estimate of SHBC's price in USD from everything the wallet can see, with a range and the reasons. This one number
// is the market price everywhere (wallet, exchange, the /trade page); it is not any single pair's last trade.
//
// Three kinds of evidence, each turned into a log-price with an uncertainty, then combined by precision
// (1 / uncertainty^2), so the firmer evidence counts for more:
//
//   1. Trades: finished atomic swaps, filled escrow orders (every pair, in USD) and the reported last trade. Each
//      counts by the square root of the SHBC it moved (not its dollar size at its own price, so overpaying for one
//      coin buys no extra say) and halves in weight every 3 days, and no one trade may outweigh all the others
//      together. The centre is the weighted median, so one odd trade can't drag it; with 3+ trades, outliers (more
//      than 3 median deviations, and at least ~2x, off) are dropped as well. Old trades grow less certain.
//   2. The order book (swap offers and open escrow orders), only when it is two-sided (someone buying and someone
//      selling): the size-weighted "micro-price" between the best bid and ask, as uncertain as half the spread.
//   3. What a coin costs to mine: the network's hash rate, a typical GPU's efficiency and a typical electricity
//      price give dollars per second, divided by the SHBC miners earn per second. A loose anchor (wide
//      uncertainty), since the real efficiency and power price vary a lot.
//
// Then the book bounds it: nobody pays more than the cheapest SHBC for sale or less than the best bid, so the
// estimate is kept between them. Offers worth under $25 do not count, so one small order can't move it.
import { UNITS } from './swapmsg.js';

export const MODEL = {
  halfLifeDays: 3,          // trade weight halves every 3 days
  hashesPerJoule: 5000,     // typical ShbeebHash GPU efficiency (a few thousand to tens of thousands H/J)
  usdPerKwh: 0.12,          // typical home electricity
  costSigma: 0.9,           // mining cost is a loose anchor (±~2.5x)
  minOfferUsd: 25,          // smaller offers neither bound the price nor count as the book (one small order can't move it)
  band: 1.28,               // ±1.28σ = 80% range
};
// The most recent trade before the exchange recorded trades on chain (0.00004018 BTC for 1,000 SHBC, 10 Dec 2026).
export const REPORTED_TRADES = [{ chain: 'btc', shbc: 1000e8, other: 4018, time: Date.UTC(2026, 11, 10, 12) / 1000, reported: true }];

const DAY = 86400;
const median = a => { const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };

/** USD per SHBC of a trade or offer, or null without a USD price for its other coin. */
export function unitUsd(x, prices) {
  const p = prices[x.chain]?.usd, u = UNITS[x.chain];
  if (!p || !u || !(x.shbc > 0) || !(x.other > 0)) return null;
  return (Number(x.other) / u * p) / (Number(x.shbc) / 1e8);
}

/** Weighted median of [{ l, w }]. */
function wmedian(pts) {
  const s = [...pts].sort((a, b) => a.l - b.l), half = s.reduce((a, p) => a + p.w, 0) / 2;
  let c = 0;
  for (const p of s) { c += p.w; if (c >= half) return p.l; }
  return s[s.length - 1].l;
}

function fromTrades(trades, prices, now) {
  // Weight by coins traded, not dollars at the trade's own price: overpaying for 1 SHBC must not make a trade count more.
  let pts = trades.map(t => {
    const usd = unitUsd(t, prices);
    if (!usd || !t.time) return null;
    const age = Math.max(0, now - t.time) / DAY, decay = 0.5 ** (age / MODEL.halfLifeDays), coins = Number(t.shbc) / 1e8;
    return { l: Math.log(usd), w: Math.sqrt(Math.max(coins, 0.01)) * decay, coins: coins * decay, age };
  }).filter(Boolean);
  const cap = list => {                                   // no single trade outweighs all the others together
    if (list.length < 2) return list;
    const W0 = list.reduce((a, p) => a + p.w, 0);
    return list.map(p => ({ ...p, w: Math.min(p.w, W0 - p.w) }));
  };
  pts = cap(pts);
  if (pts.length >= 3) {
    const m = wmedian(pts), mad = Math.max(0.25, wmedian(pts.map(p => ({ l: Math.abs(p.l - m), w: p.w }))));
    pts = cap(pts.filter(p => Math.abs(p.l - m) <= 3 * mad));
  }
  if (!pts.length) return null;
  const W = pts.reduce((a, p) => a + p.w, 0), W2 = pts.reduce((a, p) => a + p.w * p.w, 0);
  const mu = wmedian(pts);
  const mad = wmedian(pts.map(p => ({ l: Math.abs(p.l - mu), w: p.w })));         // weighted median deviation
  const nEff = W * W / W2, newest = Math.min(...pts.map(p => p.age));
  const stale = 0.3 * Math.min(newest / 7, 2);
  return { mu, sigma: Math.sqrt(0.15 ** 2 / nEff + (1.48 * mad) ** 2 + stale ** 2), n: pts.length, newest,
    dollars: pts.reduce((a, p) => a + p.coins, 0) * Math.exp(mu) };
}

/** Filled escrow trades (any pair with SHBC on one side) as { chain, shbc, other, time } for the estimate. */
export function escrowTrades(list = []) {
  return list.map(t => {
    const [b, q] = String(t.market || '').split('/');
    if (b === 'shbc') return { chain: q, shbc: Number(t.base_amount), other: Number(t.quote_amount), time: t.time, escrow: true };
    if (q === 'shbc') return { chain: b, shbc: Number(t.quote_amount), other: Number(t.base_amount), time: t.time, escrow: true };
    return null;
  }).filter(Boolean);
}

/** Open escrow orders with SHBC on one side, in the swap-offer shape ({ side, chain, shbc, other, expires }). */
export function escrowOffers(list = []) {
  return list.filter(o => o.status === 'open' && o.coin && o.shbc != null)
    .map(o => ({ side: o.side, chain: o.coin, shbc: Number(o.shbc), other: Number(o.other), expires: o.expires, escrow: true }));
}

function bookSides(offers, prices, now) {
  const live = offers.filter(o => o.expires > now).map(o => ({ ...o, usd: unitUsd(o, prices) }))
    .filter(o => o.usd && o.usd * Number(o.shbc) / 1e8 >= MODEL.minOfferUsd);
  const asks = live.filter(o => o.side === 0), bids = live.filter(o => o.side === 1);
  const best = (a, pick) => a.length ? a.reduce((x, y) => pick(x.usd, y.usd) ? x : y) : null;
  return { ask: best(asks, (x, y) => x <= y), bid: best(bids, (x, y) => x >= y) };
}

function fromBook({ ask, bid }) {
  if (!ask || !bid || bid.usd > ask.usd) return null;              // one-sided or crossed: no price, bounds only
  const av = ask.usd * ask.shbc / 1e8, bv = bid.usd * bid.shbc / 1e8;
  const micro = (ask.usd * bv + bid.usd * av) / (av + bv);
  return { mu: Math.log(micro), sigma: Math.max(0.1, (Math.log(ask.usd) - Math.log(bid.usd)) / 2) };
}

/** Dollars it costs to mine one SHBC on a typical GPU, or null without network data. */
export function miningCostUsd(network) {
  if (!network?.hashps || !network.subsidy || !network.spacing) return null;
  const usdPerSec = network.hashps / MODEL.hashesPerJoule * MODEL.usdPerKwh / 3.6e6;
  const shbcPerSec = network.subsidy / 1e8 * (1 - (network.training_share ?? 0)) / network.spacing;
  return usdPerSec / shbcPerSec;
}

/**
 * { usd, low, high, confidence, parts: [{ name, usd, share, detail }], bounds } or null.
 * trades: finished swaps ({ chain, shbc, other, time }); offers: the open book; prices: { btc: { usd }, … };
 * network: { hashps, subsidy, training_share, spacing }; now in seconds.
 */
export function estimateShbcUsd({ trades = [], offers = [], prices = {}, network = null, now = Date.now() / 1000 }) {
  const parts = [];
  const t = fromTrades([...trades, ...REPORTED_TRADES], prices, now);
  if (t) parts.push({ name: 'Recent trades', ...t,
    detail: `${t.n} trade${t.n === 1 ? '' : 's'}, about $${t.dollars < 10 ? t.dollars.toFixed(2) : Math.round(t.dollars)} of recent volume, newest ${t.newest < 1 ? 'today' : `${Math.round(t.newest)} days ago`}` });
  const sides = bookSides(offers, prices, now), b = fromBook(sides);
  if (b) parts.push({ name: 'Order book', ...b, detail: 'between the best bid and the cheapest offer, by size' });
  const cost = miningCostUsd(network);
  if (cost) parts.push({ name: 'Mining cost', mu: Math.log(cost), sigma: MODEL.costSigma,
    detail: `${(network.hashps / 1e6).toFixed(1)} MH/s at ~${MODEL.hashesPerJoule.toLocaleString('en-US')} H/J and $${MODEL.usdPerKwh}/kWh` });
  if (!parts.length) return null;

  const P = parts.reduce((a, p) => a + 1 / p.sigma ** 2, 0);
  let mu = parts.reduce((a, p) => a + p.mu / p.sigma ** 2, 0) / P;
  const sigma = 1 / Math.sqrt(P);
  const lo = sides.bid ? Math.log(sides.bid.usd) : -Infinity, hi = sides.ask ? Math.log(sides.ask.usd) : Infinity;
  const bounds = { floor: sides.bid?.usd ?? null, ceiling: sides.ask?.usd ?? null, clamped: false };
  if (lo <= hi && (mu < lo || mu > hi)) { mu = Math.min(hi, Math.max(lo, mu)); bounds.clamped = true; }
  return {
    usd: Math.exp(mu), low: Math.exp(mu - MODEL.band * sigma), high: Math.exp(mu + MODEL.band * sigma),
    confidence: sigma < 0.25 ? 'high' : sigma < 0.6 ? 'medium' : 'low', bounds,
    parts: parts.map(p => ({ name: p.name, usd: Math.exp(p.mu), share: (1 / p.sigma ** 2) / P, detail: p.detail })),
  };
}

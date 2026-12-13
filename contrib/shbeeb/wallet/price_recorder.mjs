// scripts_price_recorder.mjs
import fs from "node:fs";
import path from "node:path";

// src/swapmsg.js
var CHAIN_IDS = { btc: 1, eth: 2, bnb: 3, tron: 4, sol: 5, ltc: 6, pol: 7, usdcpol: 8, usdc: 9 };
var CHAIN_NAMES = Object.fromEntries(Object.entries(CHAIN_IDS).map(([k, v]) => [v, k]));
var UNITS = { shbc: 1e8, btc: 1e8, ltc: 1e8, doge: 1e8, bch: 1e8, eth: 1e9, bnb: 1e9, pol: 1e9, tron: 1e6, sol: 1e9, usdc: 1e6, usdcpol: 1e6, usdt: 1e6, usdttrx: 1e6 };

// src/price.js
var MODEL = {
  halfLifeDays: 3,
  // trade weight halves every 3 days
  hashesPerJoule: 5e3,
  // typical ShbeebHash GPU efficiency (a few thousand to tens of thousands H/J)
  usdPerKwh: 0.12,
  // typical home electricity
  costSigma: 0.9,
  // mining cost is a loose anchor (±~2.5x)
  minOfferUsd: 25,
  // smaller offers neither bound the price nor count as the book (one small order can't move it)
  band: 1.28
  // ±1.28σ = 80% range
};
var REPORTED_TRADES = [{ chain: "btc", shbc: 1e11, other: 4018, time: Date.UTC(2026, 11, 10, 12) / 1e3, reported: true }];
var DAY = 86400;
function unitUsd(x, prices2) {
  const p = prices2[x.chain]?.usd, u = UNITS[x.chain];
  if (!p || !u || !(x.shbc > 0) || !(x.other > 0)) return null;
  return Number(x.other) / u * p / (Number(x.shbc) / 1e8);
}
function wmedian(pts) {
  const s = [...pts].sort((a, b) => a.l - b.l), half = s.reduce((a, p) => a + p.w, 0) / 2;
  let c = 0;
  for (const p of s) {
    c += p.w;
    if (c >= half) return p.l;
  }
  return s[s.length - 1].l;
}
function fromTrades(trades, prices2, now) {
  let pts = trades.map((t) => {
    const usd = unitUsd(t, prices2);
    if (!usd || !t.time) return null;
    const age = Math.max(0, now - t.time) / DAY, decay = 0.5 ** (age / MODEL.halfLifeDays), coins = Number(t.shbc) / 1e8;
    return { l: Math.log(usd), w: Math.sqrt(Math.max(coins, 0.01)) * decay, coins: coins * decay, age };
  }).filter(Boolean);
  const cap = (list) => {
    if (list.length < 2) return list;
    const W0 = list.reduce((a, p) => a + p.w, 0);
    return list.map((p) => ({ ...p, w: Math.min(p.w, W0 - p.w) }));
  };
  pts = cap(pts);
  if (pts.length >= 3) {
    const m = wmedian(pts), mad2 = Math.max(0.25, wmedian(pts.map((p) => ({ l: Math.abs(p.l - m), w: p.w }))));
    pts = cap(pts.filter((p) => Math.abs(p.l - m) <= 3 * mad2));
  }
  if (!pts.length) return null;
  const W = pts.reduce((a, p) => a + p.w, 0), W2 = pts.reduce((a, p) => a + p.w * p.w, 0);
  const mu = wmedian(pts);
  const mad = wmedian(pts.map((p) => ({ l: Math.abs(p.l - mu), w: p.w })));
  const nEff = W * W / W2, newest = Math.min(...pts.map((p) => p.age));
  const stale = 0.3 * Math.min(newest / 7, 2);
  return {
    mu,
    sigma: Math.sqrt(0.15 ** 2 / nEff + (1.48 * mad) ** 2 + stale ** 2),
    n: pts.length,
    newest,
    dollars: pts.reduce((a, p) => a + p.coins, 0) * Math.exp(mu)
  };
}
function escrowTrades(list = []) {
  return list.map((t) => {
    const [b, q] = String(t.market || "").split("/");
    if (b === "shbc") return { chain: q, shbc: Number(t.base_amount), other: Number(t.quote_amount), time: t.time, escrow: true };
    if (q === "shbc") return { chain: b, shbc: Number(t.quote_amount), other: Number(t.base_amount), time: t.time, escrow: true };
    return null;
  }).filter(Boolean);
}
function escrowOffers(list = []) {
  return list.filter((o) => o.status === "open" && o.coin && o.shbc != null).map((o) => ({ side: o.side, chain: o.coin, shbc: Number(o.shbc), other: Number(o.other), expires: o.expires, escrow: true }));
}
function bookSides(offers, prices2, now) {
  const live = offers.filter((o) => o.expires > now).map((o) => ({ ...o, usd: unitUsd(o, prices2) })).filter((o) => o.usd && o.usd * Number(o.shbc) / 1e8 >= MODEL.minOfferUsd);
  const asks = live.filter((o) => o.side === 0), bids = live.filter((o) => o.side === 1);
  const best = (a, pick) => a.length ? a.reduce((x, y) => pick(x.usd, y.usd) ? x : y) : null;
  return { ask: best(asks, (x, y) => x <= y), bid: best(bids, (x, y) => x >= y) };
}
function fromBook({ ask, bid }) {
  if (!ask || !bid || bid.usd > ask.usd) return null;
  const av = ask.usd * ask.shbc / 1e8, bv = bid.usd * bid.shbc / 1e8;
  const micro = (ask.usd * bv + bid.usd * av) / (av + bv);
  return { mu: Math.log(micro), sigma: Math.max(0.1, (Math.log(ask.usd) - Math.log(bid.usd)) / 2) };
}
function miningCostUsd(network) {
  if (!network?.hashps || !network.subsidy || !network.spacing) return null;
  const usdPerSec = network.hashps / MODEL.hashesPerJoule * MODEL.usdPerKwh / 36e5;
  const shbcPerSec = network.subsidy / 1e8 * (1 - (network.training_share ?? 0)) / network.spacing;
  return usdPerSec / shbcPerSec;
}
function estimateShbcUsd({ trades = [], offers = [], prices: prices2 = {}, network = null, now = Date.now() / 1e3 }) {
  const parts = [];
  const t = fromTrades([...trades, ...REPORTED_TRADES], prices2, now);
  if (t) parts.push({
    name: "Recent trades",
    ...t,
    detail: `${t.n} trade${t.n === 1 ? "" : "s"}, about $${t.dollars < 10 ? t.dollars.toFixed(2) : Math.round(t.dollars)} of recent volume, newest ${t.newest < 1 ? "today" : `${Math.round(t.newest)} days ago`}`
  });
  const sides = bookSides(offers, prices2, now), b = fromBook(sides);
  if (b) parts.push({ name: "Order book", ...b, detail: "between the best bid and the cheapest offer, by size" });
  const cost = miningCostUsd(network);
  if (cost) parts.push({
    name: "Mining cost",
    mu: Math.log(cost),
    sigma: MODEL.costSigma,
    detail: `${(network.hashps / 1e6).toFixed(1)} MH/s at ~${MODEL.hashesPerJoule.toLocaleString("en-US")} H/J and $${MODEL.usdPerKwh}/kWh`
  });
  if (!parts.length) return null;
  const P = parts.reduce((a, p) => a + 1 / p.sigma ** 2, 0);
  let mu = parts.reduce((a, p) => a + p.mu / p.sigma ** 2, 0) / P;
  const sigma = 1 / Math.sqrt(P);
  const lo = sides.bid ? Math.log(sides.bid.usd) : -Infinity, hi = sides.ask ? Math.log(sides.ask.usd) : Infinity;
  const bounds = { floor: sides.bid?.usd ?? null, ceiling: sides.ask?.usd ?? null, clamped: false };
  if (lo <= hi && (mu < lo || mu > hi)) {
    mu = Math.min(hi, Math.max(lo, mu));
    bounds.clamped = true;
  }
  return {
    usd: Math.exp(mu),
    low: Math.exp(mu - MODEL.band * sigma),
    high: Math.exp(mu + MODEL.band * sigma),
    confidence: sigma < 0.25 ? "high" : sigma < 0.6 ? "medium" : "low",
    bounds,
    parts: parts.map((p) => ({ name: p.name, usd: Math.exp(p.mu), share: 1 / p.sigma ** 2 / P, detail: p.detail }))
  };
}

// scripts_price_recorder.mjs
var arg = (k, d) => {
  const i = process.argv.indexOf(k);
  return i > 0 ? process.argv[i + 1] : d;
};
var API = arg("--api", "http://127.0.0.1:8090").replace(/\/+$/, "");
var DIR = arg("--dir", "./price-history");
var PRICE_IDS = {
  btc: "bitcoin",
  ltc: "litecoin",
  eth: "ethereum",
  pol: "polygon-ecosystem-token",
  bnb: "binancecoin",
  sol: "solana",
  usdc: "usd-coin",
  usdcpol: "usd-coin",
  doge: "dogecoin",
  bch: "bitcoin-cash",
  tron: "tron",
  usdt: "tether",
  usdttrx: "tether"
};
var FINE = path.join(DIR, "fine.jsonl");
var COARSE = path.join(DIR, "coarse.jsonl");
var KEEP_FINE = 48 * 3600;
var COARSE_STEP = 600;
fs.mkdirSync(DIR, { recursive: true });
var j = async (url) => {
  const r = await fetch(url, { signal: AbortSignal.timeout(15e3) });
  if (!r.ok) throw new Error(`${url}: ${r.status}`);
  return r.json();
};
var prices = {};
var pricesAt = 0;
var bucket = [];
var bucketStart = 0;
var lastTrim = 0;
async function refreshPrices() {
  const ids = [...new Set(Object.values(PRICE_IDS))].join(",");
  const r = await j(`https://api.coingecko.com/api/v3/simple/price?ids=${ids}&vs_currencies=usd`);
  prices = Object.fromEntries(Object.entries(PRICE_IDS).filter(([, id]) => r[id]?.usd).map(([c, id]) => [c, { usd: r[id].usd }]));
  pricesAt = Date.now();
  fs.writeFileSync(path.join(DIR, "prices.json.tmp"), JSON.stringify({ t: Math.floor(pricesAt / 1e3), prices }));
  fs.renameSync(path.join(DIR, "prices.json.tmp"), path.join(DIR, "prices.json"));
}
function trimFine(now) {
  const keep = fs.existsSync(FINE) ? fs.readFileSync(FINE, "utf8").split("\n").filter((l) => {
    try {
      return JSON.parse(l).t >= now - KEEP_FINE;
    } catch {
      return false;
    }
  }) : [];
  fs.writeFileSync(FINE + ".tmp", keep.map((l) => l + "\n").join(""));
  fs.renameSync(FINE + ".tmp", FINE);
}
function flushCoarse() {
  if (!bucket.length) return;
  const avg = (k) => bucket.reduce((a, s) => a + s[k], 0) / bucket.length;
  const row = { t: bucketStart, usd: avg("usd"), low: Math.min(...bucket.map((s) => s.low)), high: Math.max(...bucket.map((s) => s.high)), n: bucket.length };
  fs.appendFileSync(COARSE, JSON.stringify(row) + "\n");
  bucket = [];
}
async function sample() {
  const now = Math.floor(Date.now() / 1e3);
  if (Date.now() - pricesAt > 6e4) await refreshPrices().catch((e2) => console.error("prices:", e2.message));
  if (!prices.btc) return;
  const [trades, offers, network, eTrades, eOrders] = await Promise.all([
    j(`${API}/api/w/trades`).then((r) => r.trades),
    j(`${API}/api/w/offers`).then((r) => r.offers),
    j(`${API}/api/w/network`),
    // the escrow exchange (every pair with SHBC); if it's down, go on with the swaps alone
    j(`${API}/api/e/trades?limit=1000`).then((r) => r.trades).catch(() => []),
    j(`${API}/api/e/orders`).then((r) => r.orders).catch(() => [])
  ]);
  const e = estimateShbcUsd({ trades: [...trades, ...escrowTrades(eTrades)], offers: [...offers, ...escrowOffers(eOrders)], prices, network, now });
  if (!e) return;
  const s = { t: now, usd: e.usd, low: e.low, high: e.high };
  fs.appendFileSync(FINE, JSON.stringify(s) + "\n");
  const b = now - now % COARSE_STEP;
  if (b !== bucketStart) {
    flushCoarse();
    bucketStart = b;
  }
  bucket.push(s);
  if (now - lastTrim > 3600) {
    trimFine(now);
    lastTrim = now;
  }
}
var loop = async () => {
  try {
    await sample();
  } catch (e) {
    console.error("sample:", e.message);
  }
};
await loop();
setInterval(loop, 1e4);
for (const sig of ["SIGTERM", "SIGINT"]) process.on(sig, () => {
  flushCoarse();
  process.exit(0);
});

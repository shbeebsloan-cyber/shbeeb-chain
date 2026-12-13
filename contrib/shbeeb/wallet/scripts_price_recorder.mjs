// Records SHBC's estimated price (src/price.js) over time for the wallet's price chart. Runs next to the coin site:
//
//   node price_recorder.mjs --api http://127.0.0.1:8090 --dir ~/shbeeb-node/front/price-history
//
// Every 10 s it computes the estimate from the site's own trades and offers (atomic swaps and the escrow exchange),
// network figures and CoinGecko USD prices
// (fetched once a minute) and appends {t, usd, low, high} to:
//   fine.jsonl    every sample, last 48 hours (trimmed once an hour)
//   coarse.jsonl  10-minute averages, kept forever
// wallet_api.py serves both as bars at /api/w/price-history/<range>. Bundle for the server with
//   npx esbuild scripts_price_recorder.mjs --bundle --platform=node --format=esm --outfile=price_recorder.mjs
import fs from 'node:fs';
import path from 'node:path';
import { estimateShbcUsd, escrowTrades, escrowOffers } from './src/price.js';

const arg = (k, d) => { const i = process.argv.indexOf(k); return i > 0 ? process.argv[i + 1] : d; };
const API = arg('--api', 'http://127.0.0.1:8090').replace(/\/+$/, '');
const DIR = arg('--dir', './price-history');
const PRICE_IDS = { btc: 'bitcoin', ltc: 'litecoin', eth: 'ethereum', pol: 'polygon-ecosystem-token', bnb: 'binancecoin',
  sol: 'solana', usdc: 'usd-coin', usdcpol: 'usd-coin', doge: 'dogecoin', bch: 'bitcoin-cash', tron: 'tron', usdt: 'tether', usdttrx: 'tether' };
const FINE = path.join(DIR, 'fine.jsonl'), COARSE = path.join(DIR, 'coarse.jsonl');
const KEEP_FINE = 48 * 3600, COARSE_STEP = 600;
fs.mkdirSync(DIR, { recursive: true });

const j = async url => { const r = await fetch(url, { signal: AbortSignal.timeout(15000) }); if (!r.ok) throw new Error(`${url}: ${r.status}`); return r.json(); };
let prices = {}, pricesAt = 0, bucket = [], bucketStart = 0, lastTrim = 0;

async function refreshPrices() {
  const ids = [...new Set(Object.values(PRICE_IDS))].join(',');
  const r = await j(`https://api.coingecko.com/api/v3/simple/price?ids=${ids}&vs_currencies=usd`);
  prices = Object.fromEntries(Object.entries(PRICE_IDS).filter(([, id]) => r[id]?.usd).map(([c, id]) => [c, { usd: r[id].usd }]));
  pricesAt = Date.now();
  // the other coins' USD prices too, so the site's pair headers can show SHBC's market price in any quote coin
  fs.writeFileSync(path.join(DIR, 'prices.json.tmp'), JSON.stringify({ t: Math.floor(pricesAt / 1000), prices }));
  fs.renameSync(path.join(DIR, 'prices.json.tmp'), path.join(DIR, 'prices.json'));
}

function trimFine(now) {
  const keep = fs.existsSync(FINE) ? fs.readFileSync(FINE, 'utf8').split('\n').filter(l => {
    try { return JSON.parse(l).t >= now - KEEP_FINE; } catch { return false; }
  }) : [];
  fs.writeFileSync(FINE + '.tmp', keep.map(l => l + '\n').join(''));
  fs.renameSync(FINE + '.tmp', FINE);
}

function flushCoarse() {
  if (!bucket.length) return;
  const avg = k => bucket.reduce((a, s) => a + s[k], 0) / bucket.length;
  const row = { t: bucketStart, usd: avg('usd'), low: Math.min(...bucket.map(s => s.low)), high: Math.max(...bucket.map(s => s.high)), n: bucket.length };
  fs.appendFileSync(COARSE, JSON.stringify(row) + '\n');
  bucket = [];
}

async function sample() {
  const now = Math.floor(Date.now() / 1000);
  if (Date.now() - pricesAt > 60_000) await refreshPrices().catch(e => console.error('prices:', e.message));
  if (!prices.btc) return;
  const [trades, offers, network, eTrades, eOrders] = await Promise.all([
    j(`${API}/api/w/trades`).then(r => r.trades), j(`${API}/api/w/offers`).then(r => r.offers), j(`${API}/api/w/network`),
    // the escrow exchange (every pair with SHBC); if it's down, go on with the swaps alone
    j(`${API}/api/e/trades?limit=1000`).then(r => r.trades).catch(() => []), j(`${API}/api/e/orders`).then(r => r.orders).catch(() => [])]);
  const e = estimateShbcUsd({ trades: [...trades, ...escrowTrades(eTrades)], offers: [...offers, ...escrowOffers(eOrders)], prices, network, now });
  if (!e) return;
  const s = { t: now, usd: e.usd, low: e.low, high: e.high };
  fs.appendFileSync(FINE, JSON.stringify(s) + '\n');
  const b = now - now % COARSE_STEP;
  if (b !== bucketStart) { flushCoarse(); bucketStart = b; }
  bucket.push(s);
  if (now - lastTrim > 3600) { trimFine(now); lastTrim = now; }
}

const loop = async () => { try { await sample(); } catch (e) { console.error('sample:', e.message); } };
await loop();
setInterval(loop, 10_000);
for (const sig of ['SIGTERM', 'SIGINT']) process.on(sig, () => { flushCoarse(); process.exit(0); });

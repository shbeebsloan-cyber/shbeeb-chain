// The escrow service (ESCROW.md): HTTP API on 127.0.0.1, proxied by shbeeb-front under /api/e/.
// Env: ESCROW_DIR (state + seed; default ./escrow-data), ESCROW_PORT (8098), ESCROW_NET (main),
//      SHBC_API (http://127.0.0.1:443-equivalent coin site; default https://shbeebcoin.com),
//      BTC_API (https://mempool.space/api), LTC_API (https://litecoinspace.org/api).
// The seed file ESCROW_DIR/seed holds a BIP39 phrase (mode 600). Create it once with --init.
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import { Escrow, fileStore } from './escrow.js';
import { ShbeebApi, EsploraApi } from './backends.js';
import { newPhrase, SHBC_NETS, BTC_NETS, LTC_NETS } from './keys.js';

const env = process.env;
const DIR = env.ESCROW_DIR || path.resolve('escrow-data');
const NET = env.ESCROW_NET || 'main';
const PORT = Number(env.ESCROW_PORT || 8098);
const SEED = path.join(DIR, 'seed');

if (process.argv.includes('--init')) {
  fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
  if (fs.existsSync(SEED)) { console.error(`${SEED} already exists; not replacing it`); process.exit(1); }
  fs.writeFileSync(SEED, newPhrase() + '\n', { mode: 0o600 });
  console.log(`escrow seed written to ${SEED}. Back it up somewhere offline: it controls every open order.`);
  process.exit(0);
}

const nets = { shbc: SHBC_NETS[NET], btc: BTC_NETS[NET], ltc: LTC_NETS[NET] };
const backends = {
  shbc: new ShbeebApi(env.SHBC_API || 'https://shbeebcoin.com'),
  btc: new EsploraApi(env.BTC_API || 'https://mempool.space/api', nets.btc),
  ltc: new EsploraApi(env.LTC_API || 'https://litecoinspace.org/api', nets.ltc),
};
const escrow = new Escrow({ seed: fs.readFileSync(SEED, 'utf8'), backends, nets, store: fileStore(path.join(DIR, 'state.json')),
  log: m => console.log(new Date().toISOString(), m) });

const json = (res, code, body) => {
  // Connection: close — the coin site splices this connection through to us; kept alive, the next request on it
  // (Cloudflare reuses origin connections) would reach the escrow instead of the wallet API.
  res.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', 'Access-Control-Allow-Origin': '*', Connection: 'close' });
  res.end(JSON.stringify(body, (k, v) => (typeof v === 'bigint' ? String(v) : v)));
};
const hits = new Map();          // ip -> recent POST times
const limited = ip => {
  const now = Date.now(), list = (hits.get(ip) || []).filter(t => now - t < 3_600_000);
  list.push(now); hits.set(ip, list);
  return list.length > 30;
};
let reservesCache = { at: 0, body: null };

http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, 'http://x');
    const p = url.pathname.replace(/^.*?\/api\/e(?=\/)/, '');    // also under a site prefix (/coin/api/e/...)
    if (req.method === 'OPTIONS') { res.writeHead(204, { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Headers': 'Content-Type', Connection: 'close' }); return res.end(); }
    let body = {};
    if (req.method === 'POST') {
      const ip = req.headers['cf-connecting-ip'] || req.headers['x-forwarded-for']?.split(',')[0].trim() || req.socket.remoteAddress;
      if (limited(ip)) return json(res, 429, { error: 'too many requests; try again later' });
      let raw = '';
      for await (const c of req) { raw += c; if (raw.length > 4000) return json(res, 413, { error: 'too large' }); }
      try { body = JSON.parse(raw || '{}'); } catch { return json(res, 400, { error: 'body must be JSON' }); }
    }
    let m;
    if (req.method === 'GET' && p === '/orders') return json(res, 200, { orders: escrow.openOrders() });
    if (req.method === 'POST' && p === '/orders') return json(res, 200, escrow.createOrder(body));
    if (req.method === 'GET' && (m = p.match(/^\/orders\/([0-9a-f]{16})$/))) {
      const o = escrow.s.orders[m[1]];
      return o ? json(res, 200, escrow.publicOrder(o)) : json(res, 404, { error: 'no such order' });
    }
    if (req.method === 'POST' && (m = p.match(/^\/orders\/([0-9a-f]{16})\/cancel$/))) return json(res, 200, escrow.cancel(m[1], body.token));
    if (req.method === 'POST' && (m = p.match(/^\/orders\/([0-9a-f]{16})\/take$/))) return json(res, 200, escrow.take(m[1], body));
    if (req.method === 'GET' && (m = p.match(/^\/takes\/([0-9a-f]{16})$/))) {
      const t = escrow.s.takes[m[1]];
      return t ? json(res, 200, escrow.publicTake(t)) : json(res, 404, { error: 'no such take' });
    }
    if (req.method === 'GET' && p === '/reserves') {
      if (Date.now() - reservesCache.at > 60_000) reservesCache = { at: Date.now(), body: await escrow.reserves() };
      return json(res, 200, reservesCache.body);
    }
    json(res, 404, { error: 'not found' });
  } catch (e) { json(res, 400, { error: e.message }); }
}).listen(PORT, '127.0.0.1', () => console.log(`escrow on 127.0.0.1:${PORT} (${NET})`));

const loop = async () => { try { await escrow.tick(); } catch (e) { console.error('tick:', e.message); } setTimeout(loop, 20_000); };
loop();

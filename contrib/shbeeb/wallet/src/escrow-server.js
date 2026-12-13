// The escrow service (ESCROW.md): HTTP API on 127.0.0.1, proxied by shbeeb-front under /api/e/.
// Env: ESCROW_DIR (state + seed; default ./escrow-data), ESCROW_PORT (8098), ESCROW_NET (main),
//      SHBC_API (http://127.0.0.1:443-equivalent coin site; default https://shbeebcoin.com),
//      BTC_API (https://mempool.space/api), LTC_API (https://litecoinspace.org/api), BITCORE_API (DOGE, BCH),
//      ETH_RPC, BNB_RPC, POL_RPC, SOL_RPC, TRON_API (+ TRON_KEY), ESCROW_COINS (comma list; default: all).
//      POOL_API: the Shbeeb pool that meters GPU rentals (default https://shbeebpool.com/coin; RENTALS.md).
//      RENT_FEE_BPS: GPU rental fee in hundredths of a percent (default 300 = 3%), paid to the same FEE_ADDRESSES.
//      FEE_BPS: trading fee in hundredths of a percent (50 = 0.5%). FEE_ADDRESSES: JSON, per coin where its fees go:
//      an address, "gas" (the chain's gas station for ETH/POL/TRX, else the escrow's gas fund), or for SHBC/BTC/LTC/
//      DOGE/BCH a split such as [{"to":"bc1…","share":50},{"to":"gas","share":50}]. A coin left out pays no fee.
// Gas funds:  node escrow.mjs funds                         what each gas fund and station holds
//             node escrow.mjs withdraw <coin> <to> [amount] send a gas fund's coins (amount in the coin's unit; default all)
// The seed file ESCROW_DIR/seed holds a BIP39 phrase (mode 600). Create it once with --init.
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import { Escrow, fileStore, memStore, FUND_INDEX } from './escrow.js';
import { Rentals } from './rentals.js';
import { ShbeebApi, EsploraApi } from './backends.js';
import { BitcoreApi } from './legacy.js';
import { utxoVault, evmVault, solVault, tronVault } from './escrowVaults.js';
import { COIN_IDS, COINS } from './coins.js';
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
const net = NET === 'main' ? 'main' : 'test';
const ENABLED = (env.ESCROW_COINS || COIN_IDS.join(',')).split(',').map(s => s.trim()).filter(Boolean);
const vaults = e => {
  const r = e.root, bitcore = env.BITCORE_API || 'https://api.bitcore.io/api', bnet = NET === 'main' ? 'mainnet' : 'testnet';
  const evm = (coin, rpc, chainId, account = 0) => evmVault(coin, { root: r, rpc, chainId, account });
  const all = {
    shbc: () => utxoVault('shbc', { root: r, backend: new ShbeebApi(env.SHBC_API || 'https://shbeebcoin.com'), net: nets.shbc, coinType: 9733 }),
    btc: () => utxoVault('btc', { root: r, backend: new EsploraApi(env.BTC_API || 'https://mempool.space/api', nets.btc), net: nets.btc, coinType: 0 }),
    ltc: () => utxoVault('ltc', { root: r, backend: new EsploraApi(env.LTC_API || 'https://litecoinspace.org/api', nets.ltc), net: nets.ltc, coinType: 2 }),
    doge: () => utxoVault('doge', { root: r, backend: new BitcoreApi('doge', bitcore, bnet), network: net, coinType: 3 }),
    bch: () => utxoVault('bch', { root: r, backend: new BitcoreApi('bch', bitcore, bnet), network: net, coinType: 145 }),
    eth: () => evm('eth', env.ETH_RPC || 'https://ethereum-rpc.publicnode.com', 1),
    usdc: () => evm('usdc', env.ETH_RPC || 'https://ethereum-rpc.publicnode.com', 1, 1),
    usdt: () => evm('usdt', env.ETH_RPC || 'https://ethereum-rpc.publicnode.com', 1, 2),
    bnb: () => evm('bnb', env.BNB_RPC || 'https://bsc-rpc.publicnode.com', 56),
    pol: () => evm('pol', env.POL_RPC || 'https://polygon-bor-rpc.publicnode.com', 137),
    usdcpol: () => evm('usdcpol', env.POL_RPC || 'https://polygon-bor-rpc.publicnode.com', 137, 1),
    sol: () => solVault({ seed: e.seedBytes, rpc: env.SOL_RPC || 'https://solana-rpc.publicnode.com' }),
    tron: () => tronVault('tron', { root: r, api: env.TRON_API || 'https://api.trongrid.io' }),
    usdttrx: () => tronVault('usdttrx', { root: r, api: env.TRON_API || 'https://api.trongrid.io' }),
  };
  return Object.fromEntries(ENABLED.filter(c => all[c]).map(c => [c, all[c]()]));
};
const feeTo = JSON.parse(env.FEE_ADDRESSES || '{}');
const feeBps = Number(env.FEE_BPS || 0);
if (!(feeBps >= 0 && feeBps <= 500)) throw new Error('FEE_BPS must be between 0 and 500 (5%)');

// ---- gas fund commands: no state file, no server
const cmd = process.argv[2];
if (cmd === 'funds' || cmd === 'withdraw') {
  const e = new Escrow({ seed: fs.readFileSync(SEED, 'utf8'), vaults, store: memStore() });
  if (cmd === 'funds') {
    for (const c of Object.keys(e.vaults)) {
      const v = e.vaults[c], a = e.gasAddress(c), station = a === v.stationAddress;
      const h = station ? null : await v.holdings({ coin: c, index: FUND_INDEX, address: a }).catch(x => ({ err: x.message }));
      console.log(`${c.padEnd(8)} ${a}  ${station ? '(gas station)' : h.err ? h.err : `${Number(h.deep) / COINS[c].unit} ${COINS[c].symbol} (${Number(h.seen) / COINS[c].unit} incl. unconfirmed)`}`);
    }
  } else {
    const [, , , coin, to, amount] = process.argv;
    const v = e.vault(coin), dep = { coin, index: FUND_INDEX, address: v.address(FUND_INDEX) };
    if (!v.validAddress(to)) throw new Error(`${to} is not a valid ${coin} address`);
    const h = await v.holdings(dep);
    const b = await v.build(dep, [{ to, amount: amount ?? null }], h);
    if (!b?.txs) throw new Error(`nothing to send (${coin} gas fund holds ${h.deep})`);
    for (const t of b.txs) { await v.broadcast(t); console.log(`sent ${t.amount} to ${t.to}: ${t.id}`); }
  }
  process.exit(0);
}

const escrow = new Escrow({ seed: fs.readFileSync(SEED, 'utf8'), vaults, store: fileStore(path.join(DIR, 'state.json')), opts: { feeBps, feeTo },
  log: m => console.log(new Date().toISOString(), m) });
const rentFeeBps = Number(env.RENT_FEE_BPS ?? 300);                      // GPU rental fee (3%), separate from trades
if (!(rentFeeBps >= 0 && rentFeeBps <= 1000)) throw new Error('RENT_FEE_BPS must be between 0 and 1000 (10%)');
const rentals = new Rentals(escrow, { pool: env.POOL_API || 'https://shbeebpool.com/coin', opts: { feeBps: rentFeeBps, ...JSON.parse(env.RENT_OPTS || '{}') } });   // RENT_OPTS: tests only
console.log(`GPU rental fee ${rentFeeBps / 100}% (same fee addresses as trades)`);
for (const [c, spec] of Object.entries(feeTo)) {
  const v = escrow.vaults[c];
  if (!v) { console.log(`FEE_ADDRESSES: ${c} is not enabled here; its fee setting waits until it is`); delete feeTo[c]; continue; }
  const list = Array.isArray(spec) ? spec : [{ to: spec, share: 100 }];
  if (Array.isArray(spec) && !['segwit', 'legacy'].includes(COINS[c].kind)) throw new Error(`FEE_ADDRESSES: only UTXO coins can split their fee (${c})`);
  if (Math.abs(list.reduce((a, x) => a + Number(x.share), 0) - 100) > 1e-9) throw new Error(`FEE_ADDRESSES: ${c} shares must add up to 100`);
  for (const x of list) if (x.to !== 'gas' && !v.validAddress(x.to)) throw new Error(`FEE_ADDRESSES: ${c} address is not valid`);
}
if (feeBps) for (const [c, spec] of Object.entries(feeTo)) {
  const list = Array.isArray(spec) ? spec : [{ to: spec, share: 100 }];
  console.log(`fee ${feeBps / 100}% on ${c}: ${list.map(x => `${x.share}% to ${x.to === 'gas' ? `gas (${escrow.gasAddress(c)})` : x.to}`).join(', ')}`);
}

const json = (res, code, body) => {
  // Connection: close — the coin site splices this connection through to us; kept alive, the next request on it
  // (Cloudflare reuses origin connections) would reach the escrow instead of the wallet API.
  res.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', 'Access-Control-Allow-Origin': '*', Connection: 'close' });
  res.end(JSON.stringify(body, (k, v) => (typeof v === 'bigint' ? String(v) : v)));
};
const hits = new Map();          // ip or key -> recent POST times
const limited = (who, max) => {
  const now = Date.now(), list = (hits.get(who) || []).filter(t => now - t < 3_600_000);
  list.push(now); hits.set(who, list);
  if (hits.size > 20_000) hits.clear();
  return list.length > max;
};
let reservesCache = { at: 0, body: null };

http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, 'http://x');
    const p = url.pathname.replace(/^.*?\/api\/e(?=\/)/, '');    // also under a site prefix (/coin/api/e/...)
    if (req.method === 'OPTIONS') { res.writeHead(204, { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Headers': 'Content-Type, Authorization', 'Access-Control-Allow-Methods': 'GET, POST', Connection: 'close' }); return res.end(); }
    let acct, rig = null;
    const isRig = /^Bearer\s+shbr_/.test(req.headers.authorization || '');     // a rental rig's token, not an API key
    try {
      if (isRig) rig = rentals.rigFor(req.headers.authorization); else acct = escrow.account(req.headers.authorization);
    } catch (e) { return json(res, 401, { error: e.message }); }
    let body = {};
    if (req.method === 'POST') {
      const ip = req.headers['cf-connecting-ip'] || req.headers['x-forwarded-for']?.split(',')[0].trim() || req.socket.remoteAddress;
      const quota = rig ? limited(`r:${rig.id}`, 900) : acct ? limited(`k:${acct.id}`, 600)
        : limited(p === '/rent/rigs' ? `rig:${ip}` : ip, p === '/keys' || p === '/rent/rigs' ? 5 : 30);
      if (quota) return json(res, 429, { error: 'too many requests; try again later' });
      let raw = '';
      for await (const c of req) { raw += c; if (raw.length > 4000) return json(res, 413, { error: 'too large' }); }
      try { body = JSON.parse(raw || '{}'); } catch { return json(res, 400, { error: 'body must be JSON' }); }
    }
    let m;
    const need = () => { if (!acct) throw Object.assign(new Error('this needs an API key (Authorization: Bearer shbk_...)'), { code: 401 }); return acct; };
    if (req.method === 'GET' && p === '/orders') return json(res, 200, { orders: escrow.openOrders(url.searchParams.get('market') || undefined) });
    if (req.method === 'GET' && p === '/book') return json(res, 200, escrow.book(String(url.searchParams.get('market') || '')));
    if (req.method === 'GET' && p === '/trades') return json(res, 200, { trades: escrow.trades(url.searchParams.get('market') || undefined, url.searchParams.get('limit')) });
    if (req.method === 'GET' && p === '/ticker') return json(res, 200, escrow.ticker(String(url.searchParams.get('market') || '')));
    if (req.method === 'GET' && p === '/markets') return json(res, 200, { markets: escrow.markets() });
    if (req.method === 'GET' && p === '/coins') return json(res, 200, { coins: escrow.coins() });
    if (req.method === 'POST' && p === '/keys') return json(res, 200, escrow.createKey(body));
    if (req.method === 'GET' && p === '/me') return json(res, 200, escrow.mine(need()));
    if (req.method === 'POST' && p === '/me/addresses') return json(res, 200, escrow.setAddresses(need(), body.addresses));
    if (req.method === 'POST' && p === '/me/revoke') return json(res, 200, escrow.revoke(need()));
    if (req.method === 'POST' && p === '/orders') return json(res, 200, escrow.createOrder(body, acct));
    if (req.method === 'GET' && (m = p.match(/^\/orders\/([0-9a-f]{16})$/))) {
      const o = escrow.s.orders[m[1]];
      return o ? json(res, 200, escrow.publicOrder(o)) : json(res, 404, { error: 'no such order' });
    }
    if (req.method === 'POST' && (m = p.match(/^\/orders\/([0-9a-f]{16})\/cancel$/))) return json(res, 200, escrow.cancel(m[1], body.token, acct));
    if (req.method === 'POST' && (m = p.match(/^\/orders\/([0-9a-f]{16})\/take$/))) return json(res, 200, escrow.take(m[1], body, acct));
    if (req.method === 'GET' && (m = p.match(/^\/takes\/([0-9a-f]{16})$/))) {
      const t = escrow.s.takes[m[1]];
      return t ? json(res, 200, escrow.publicTake(t)) : json(res, 404, { error: 'no such take' });
    }
    // GPU rentals (RENTALS.md)
    const needRig = () => { if (!rig) throw Object.assign(new Error('this needs the rig token (Authorization: Bearer shbr_...)'), { code: 401 }); return rig; };
    if (req.method === 'GET' && p === '/rent/rigs') return json(res, 200, { rigs: rentals.listRigs(), coins: rentals.coins(), fee_bps: Number(rentals.o.feeBps || 0) });
    if (req.method === 'POST' && p === '/rent/rigs') return json(res, 200, rentals.registerRig(body));
    if (req.method === 'GET' && p === '/rent/rig') return json(res, 200, rentals.publicRig(needRig(), true));
    if (req.method === 'POST' && p === '/rent/rig') return json(res, 200, rentals.updateRig(needRig(), body));
    if (req.method === 'POST' && p === '/rent/rig/remove') return json(res, 200, rentals.removeRig(needRig()));
    if (req.method === 'POST' && p === '/rent/rig/stop') return json(res, 200, rentals.sellerStop(needRig()));
    if (req.method === 'POST' && p === '/rent/agent') return json(res, 200, rentals.agent(needRig(), body.stats, body.bye === true));
    if (req.method === 'POST' && p === '/rent/rentals') return json(res, 200, rentals.createRental(body));
    if (req.method === 'GET' && (m = p.match(/^\/rent\/rentals\/([0-9a-f]{16})$/))) {
      const r = escrow.s.rentals[m[1]];
      return r ? json(res, 200, rentals.publicRental(r)) : json(res, 404, { error: 'no such rental' });
    }
    if (req.method === 'POST' && (m = p.match(/^\/rent\/rentals\/([0-9a-f]{16})\/stop$/))) return json(res, 200, rentals.stop(m[1], body.token));
    if (req.method === 'GET' && p === '/fees') return json(res, 200, escrow.fees());
    if (req.method === 'GET' && p === '/reserves') {
      if (Date.now() - reservesCache.at > 60_000) reservesCache = { at: Date.now(), body: await escrow.reserves() };
      return json(res, 200, reservesCache.body);
    }
    json(res, 404, { error: 'not found' });
  } catch (e) { json(res, e.code === 401 ? 401 : 400, { error: e.message }); }
}).listen(PORT, '127.0.0.1', () => console.log(`escrow on 127.0.0.1:${PORT} (${NET})`));

const loop = async () => {
  try { await escrow.tick(); } catch (e) { console.error('tick:', e.message); }
  try { await rentals.tick(); } catch (e) { console.error('rentals:', e.message); }
  setTimeout(loop, 20_000);
};
loop();

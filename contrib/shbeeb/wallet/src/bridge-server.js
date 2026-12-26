// The wSHBC bridge service (WRAPPED.md): HTTP API on 127.0.0.1, proxied by shbeeb-front under /api/b/.
// Env: BRIDGE_DIR (state + seed; default ./bridge-data), BRIDGE_PORT (8099), BRIDGE_NET (main | test | regtest),
//      SHBC_API (our own node's wallet API, seed/wallet_api.py; default http://127.0.0.1:8097; main refuses any other machine),
//      BASE_RPC (space/comma list; default public Base RPCs), BASE_RPC_2 (a second, independent list: every unwrap is
//      checked there too before it is paid),
//      WSHBC_CONTRACT (the deployed contract), START_BLOCK (its deployment block), COLD_ADDRESS (owners' 2-of-3 SHBC
//      address), and optional limits in whole SHBC: WRAP_FEE, UNWRAP_FEE, MIN_WRAP, MAX_WRAP, MAX_AUTO_UNWRAP, HOT_MAX,
//      WRAP_CONF, EVM_CONF, TICK_SECONDS (default 30).
//   node bridge.mjs --init       create the seed (BRIDGE_DIR/seed, mode 600). Back it up offline.
//   node bridge.mjs --addresses  print the minter (Base) and hot wallet (SHBC) addresses, for deploying and funding
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import { Bridge } from './bridge.js';
import { fileStore } from './escrow.js';
import { ShbeebApi } from './backends.js';
import { evmProvider } from './evm.js';
import { newPhrase, SHBC_NETS } from './keys.js';
import { visitorOf, ownNode, otherRpcs } from './serverutil.js';

const env = process.env;
const DIR = env.BRIDGE_DIR || path.resolve('bridge-data');
const SEED = path.join(DIR, 'seed');
const NET = env.BRIDGE_NET || 'main';
const PORT = Number(env.BRIDGE_PORT || 8099);
const BASE_RPC = env.BASE_RPC || 'https://mainnet.base.org https://base.llamarpc.com';
// a second, independent look at every unwrap before it is paid: servers of companies BASE_RPC doesn't use
const BASE_RPC_2 = otherRpcs(BASE_RPC, env.BASE_RPC_2 || 'https://base-rpc.publicnode.com https://base.drpc.org');
const SHBC_API = env.SHBC_API || 'http://127.0.0.1:8097';
if (NET === 'main' && !ownNode(SHBC_API)) {
  console.error(`SHBC_API is ${SHBC_API}: the bridge mints for deposits it reads there, so it must be our own node on this machine ` +
    '(seed/wallet_api.py, default http://127.0.0.1:8097). Not starting.');
  process.exit(1);
}

if (process.argv.includes('--init')) {
  fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
  if (fs.existsSync(SEED)) { console.error(`${SEED} already exists; not replacing it`); process.exit(1); }
  fs.writeFileSync(SEED, newPhrase() + '\n', { mode: 0o600 });
  console.log(`bridge seed written to ${SEED}. Back it up offline: it controls the hot wallet and the minter key.`);
  process.exit(0);
}

const sats = (name, def) => (env[name] != null ? BigInt(Math.round(Number(env[name]) * 1e8)) : def);
const S = 100_000_000n;
const opts = {
  wrapFee: sats('WRAP_FEE', 10n * S), unwrapFee: sats('UNWRAP_FEE', 2n * S), minWrap: sats('MIN_WRAP', 50n * S),
  maxWrap: sats('MAX_WRAP', 20_000n * S), maxAutoUnwrap: sats('MAX_AUTO_UNWRAP', 10_000n * S), hotMax: sats('HOT_MAX', 20_000n * S),
  coldAddress: env.COLD_ADDRESS || '', startBlock: Number(env.START_BLOCK || 0),
  ...(env.WRAP_CONF ? { wrapConf: Number(env.WRAP_CONF) } : {}), ...(env.EVM_CONF ? { evmConf: Number(env.EVM_CONF) } : {}),
};
const seed = fs.readFileSync(SEED, 'utf8');
const contract = env.WSHBC_CONTRACT || '0x0000000000000000000000000000000000000001';
const bridge = new Bridge({ seed, shbc: { backend: new ShbeebApi(SHBC_API), net: SHBC_NETS[NET] },
  evm: { provider: evmProvider(BASE_RPC), second: BASE_RPC_2 ? evmProvider(BASE_RPC_2) : null, contract }, store: fileStore(path.join(DIR, 'state.json')), opts, log: m => console.log(m) });

if (process.argv.includes('--addresses')) {
  console.log(`minter (Base, needs a little ETH on Base for gas): ${bridge.minterAddress}`);
  console.log(`hot wallet (SHBC): ${bridge.hot.address}`);
  process.exit(0);
}
if (!env.WSHBC_CONTRACT) { console.error('set WSHBC_CONTRACT to the deployed contract address'); process.exit(1); }

const json = (res, code, body) => {
  res.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', 'Access-Control-Allow-Origin': '*', Connection: 'close' });
  res.end(JSON.stringify(body));
};
http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, 'http://x');
    const p = url.pathname.replace(/^\/api\/b/, '');
    const caller = visitorOf(req);
    if (req.method !== 'GET') return json(res, 405, { error: 'GET only' });
    if (p === '/info') return json(res, 200, await bridge.info());
    if (p === '/activity') return json(res, 200, { activity: bridge.activity() });
    let m;
    if ((m = p.match(/^\/deposit\/(0x[0-9a-fA-F]{40})$/))) { bridge.depositAddress(m[1], caller); return json(res, 200, bridge.history(m[1])); }
    if ((m = p.match(/^\/history\/(0x[0-9a-fA-F]{40})$/))) return json(res, 200, bridge.history(m[1]));
    return json(res, 404, { error: 'not found' });
  } catch (e) { return json(res, 400, { error: e.message }); }
}).listen(PORT, '127.0.0.1', () => console.log(`bridge API on 127.0.0.1:${PORT}, minter ${bridge.minterAddress}, contract ${contract}`));

let busy = false;
const tick = async () => {
  if (busy) return;
  busy = true;
  try { await bridge.tick(); } catch (e) { console.error('tick:', e.message); }
  busy = false;
};
tick();
setInterval(tick, Number(env.TICK_SECONDS || 30) * 1000);

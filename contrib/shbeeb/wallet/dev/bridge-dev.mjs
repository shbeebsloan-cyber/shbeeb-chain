// Local wSHBC test: everything on this computer, nothing real, no real coins.
//   npm run wshbc-test     starts it and leaves it running: open http://127.0.0.1:4620/test (Ctrl+C stops it)
//   npm run wshbc-check    starts it, runs a full wrap + unwrap by itself, prints PASS/FAIL, stops
// What runs: a private Shbeeb Coin chain (regtest, a new block every 10 s), a local chain standing in for Base
// (chain ID 31337) with the real WrappedShbc contract, the real bridge service (src/bridge-server.js), and the wallet
// page. The test page hands out test SHBC and test ETH. Everything is deleted when it stops.
import http from 'node:http';
import net from 'node:net';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import ganache from 'ganache';
import { JsonRpcProvider, ContractFactory, Contract, HDNodeWallet, Wallet, NonceManager, parseEther, formatEther, isAddress } from 'ethers';
import { startChain, sleep } from '../test/chains.js';
import { newPhrase } from '../src/keys.js';
import { ABI, BYTECODE } from '../src/wshbcContract.js';

const CHECK = process.argv.includes('--check');
const HERE = path.dirname(fileURLToPath(import.meta.url));
const WEB = path.resolve(HERE, '../web');
// the automatic check uses its own ports, so it also works while the hands-on test is running
const OFF = CHECK ? 100 : 0;
const PORT = 4620 + OFF, NODE_RPC = 29931 + OFF, NODE_P2P = 29932 + OFF, SHBC_API = 29933 + OFF, EVM = 29945 + OFF, BRIDGE = 29946 + OFF;
const S = 100_000_000n;
const kids = [];
let A = null, dir = null;
// stop everything first, then delete: deleting while the node or bridge still runs lets them write the folders again
let stopping = false;
async function shutdown(code = 0) {
  if (stopping) return; stopping = true;
  kids.forEach(k => { try { k.kill(); } catch {} });
  await sleep(1500);
  try { if (A) await A.stop(); } catch {}                       // stops the node, then removes its folder
  try { if (dir) fs.rmSync(dir, { recursive: true, force: true }); } catch {}
  process.exit(code);
}
process.on('SIGINT', () => { console.log('\nStopping and deleting the test chains…'); shutdown(0); });
process.on('SIGTERM', () => shutdown(0));
process.on('unhandledRejection', e => { console.error('error:', e?.message || e); shutdown(1); });

for (const p of [PORT, NODE_RPC, NODE_P2P, SHBC_API, EVM, BRIDGE]) {
  const free = await new Promise(r => { const t = net.createServer().once('error', () => r(false)).once('listening', () => t.close(() => r(true))).listen(p, '127.0.0.1'); });
  if (!free) {
    console.error(`Port ${p} is already in use, so another ${CHECK ? 'check' : 'hands-on test'} is probably still running. Stop it (Ctrl+C in its window) and try again.`);
    process.exit(1);
  }
}
console.log('Starting the local wSHBC test (takes about a minute)…');
A = await startChain(CHECK ? 'wshbc-check' : 'wshbc-test', NODE_RPC, NODE_P2P, SHBC_API);
dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wshbc-bridge-'));
const seed = newPhrase();
fs.writeFileSync(path.join(dir, 'seed'), seed + '\n', { mode: 0o600 });
const minter = HDNodeWallet.fromPhrase(seed), owner = Wallet.createRandom();
const g = ganache.server({ logging: { quiet: true }, chain: { chainId: 31337 }, miner: { blockTime: 2 },
  wallet: { accounts: [owner, minter].map(k => ({ secretKey: k.privateKey, balance: '0x' + parseEther('1000').toString(16) })) } });
await new Promise(r => g.listen(EVM, '127.0.0.1', r));
kids.push({ kill: () => g.close().catch(() => {}) });
const evm = new JsonRpcProvider(`http://127.0.0.1:${EVM}`, undefined, { staticNetwork: true });
const ow = new NonceManager(new Wallet(owner.privateKey, evm));
// cap 50,000, the bridge may mint 20,000 a day, smallest unwrap 5: the same as the real launch
const token = await (await new ContractFactory(ABI, BYTECODE, ow).deploy(owner.address, minter.address, 50_000n * S, 20_000n * S, 5n * S)).waitForDeployment();
const contract = await token.getAddress();
const br = spawn(process.execPath, [path.resolve(HERE, '../src/bridge-server.js')], { stdio: CHECK ? 'ignore' : 'inherit', env: { ...process.env,
  BRIDGE_DIR: dir, BRIDGE_NET: 'regtest', BRIDGE_PORT: String(BRIDGE), SHBC_API: `http://127.0.0.1:${SHBC_API}`, BASE_RPC: `http://127.0.0.1:${EVM}`,
  BASE_RPC_2: `http://localhost:${EVM}`,   // stands in for the second, independent server
   WSHBC_CONTRACT: contract, WRAP_CONF: process.env.WRAP_CONF || '3', EVM_CONF: '1', TICK_SECONDS: '5', HOT_MAX: '2000' } });
kids.push(br);
const miner = setInterval(() => A.mine(1).catch(() => {}), 10_000);
const bridge = async p => (await fetch(`http://127.0.0.1:${BRIDGE}/api/b${p}`)).json();
for (let i = 0; i < 60; i++) { try { await bridge('/info'); break; } catch { await sleep(500); } }

const walletUrl = `http://127.0.0.1:${PORT}/?network=regtest&shbcApi=http://127.0.0.1:${SHBC_API}&baseRpc=http://127.0.0.1:${EVM}`
  + `&bridgeApi=http://127.0.0.1:${BRIDGE}/api/b&wshbc=${contract}`;

// ---------------------------------------------------------------- automatic check
if (CHECK) {
  let failed = 0;
  const ok = (cond, what) => { console.log(`${cond ? 'PASS' : 'FAIL'}  ${what}`); if (!cond) failed++; };
  const until = async (fn, secs = 180) => { for (let i = 0; i < secs; i++) { const v = await fn().catch(() => null); if (v) return v; await sleep(1000); } return null; };
  const user = new Wallet(Wallet.createRandom().privateKey, evm);
  await (await ow.sendTransaction({ to: user.address, value: parseEther('0.05') })).wait();
  const h = await bridge(`/deposit/${user.address}`);
  ok(/^shbrt1/.test(h.deposit || ''), `bridge gives a deposit address (${h.deposit})`);
  await A.rpc('sendtoaddress', h.deposit, 200);
  const minted = await until(async () => (await token.balanceOf(user.address)) > 0n);
  ok(minted && (await token.balanceOf(user.address)) === 190n * S, 'wrap 200 SHBC → 190 wSHBC arrive (10 SHBC fee)');
  const info = await bridge('/info');
  ok(BigInt(info.reserve.total) >= BigInt(info.supply), `fully backed: ${Number(info.reserve.total) / 1e8} SHBC held for ${Number(info.supply) / 1e8} wSHBC`);
  const to = await A.rpc('getnewaddress');
  await (await new Contract(contract, ABI, user).unwrap(50n * S, to)).wait();
  ok((await token.balanceOf(user.address)) === 140n * S, 'unwrap 50 wSHBC: burned right away');
  const paid = await until(async () => { const u = await (await fetch(`http://127.0.0.1:${SHBC_API}/api/w/utxos/${to}`)).json();
    const sum = u.utxos.reduce((a, x) => a + BigInt(x.amount), 0n); return sum > 0n && u.utxos.every(x => x.height > 0) ? sum : null; });
  ok(paid === 48n * S, `48 SHBC arrive at the SHBC address (2 SHBC fee), confirmed`);
  const again = await token.balanceOf(user.address);
  await sleep(15_000);
  const hist = await bridge(`/history/${user.address}`);
  ok(hist.unwraps.length === 1 && hist.unwraps[0].status === 'paid' && (await token.balanceOf(user.address)) === again, 'paid once, nothing minted or paid twice');
  console.log(failed ? `\n${failed} check(s) FAILED` : '\nAll checks passed.');
  await shutdown(failed ? 1 : 0);
}

// ---------------------------------------------------------------- the wallet page and the test page
const TYPES = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.map': 'application/json' };
const page = () => `<!doctype html><meta charset=utf-8><title>wSHBC local test</title>
<style>body{font:15px -apple-system,Segoe UI,sans-serif;background:#0d0f14;color:#e8eaf0;max-width:860px;margin:30px auto;padding:0 20px}
a{color:#6aa7ff}.card{background:#151922;border:1px solid #262c3d;border-radius:14px;padding:18px;margin:14px 0}
input{width:100%;box-sizing:border-box;background:#0f131c;color:#e8eaf0;border:1px solid #262c3d;border-radius:8px;padding:9px;font:13px ui-monospace,Menlo,monospace;margin:4px 0 8px}
button{background:#f2b84b;border:0;border-radius:8px;padding:9px 14px;font-weight:600;cursor:pointer;margin-right:6px}.m{color:#8b93a7}
code{background:#0f131c;padding:2px 5px;border-radius:5px}li{margin:6px 0}#out{white-space:pre-wrap;font:13px ui-monospace,Menlo,monospace;color:#3fcf8e}</style>
<h1>wSHBC local test</h1>
<p class=m>Everything here runs on this computer with test coins. Nothing touches real Base, real SHBC or real money.
A new SHBC block comes every 10 seconds, and wraps need 3 confirmations here (30 on the real one).</p>
<div class=card><b>1. Open the wallet:</b> <a href="${walletUrl}" target=_blank>open the test wallet</a><br>
<span class=m>Make a new wallet there (any password; it is only a test). It shows “regtest network”.</span></div>
<div class=card><b>2. Get test coins</b><br>
<label>Your SHBC address (Wallet → Shbeeb Coin → Receive, starts with shbrt1)</label><input id=shbc placeholder="shbrt1…">
<label>Your ETH address (Wallet → Ethereum on Base → Receive, or MetaMask)</label><input id=eth placeholder="0x…">
<button onclick="go('fund')">Send me 500 test SHBC + 0.05 test ETH</button><button onclick="go('mine')">Mine 5 SHBC blocks now</button>
<div id=out></div></div>
<div class=card><b>3. Try it</b> (in the wallet's <b>wSHBC</b> tab)<ol>
<li>Wrap 200 SHBC with “Wrap from this wallet”. In about a minute you have 190 wSHBC (10 is the fee).</li>
<li>Unwrap 50 wSHBC to your SHBC address. About a minute later 48 SHBC arrive (2 is the fee).</li>
<li>Check that “Backing” always says Fully backed, and that “Your wraps” / “Your unwraps” say Done.</li>
<li>Optional, MetaMask: press “Add wSHBC to MetaMask”. It adds a network called <i>Shbeeb local test</i> and the token.
Send test ETH to your MetaMask address above, then use “Use MetaMask” to wrap into MetaMask and “Unwrap with MetaMask”.
Afterwards remove that network in MetaMask (it only exists while this test runs).</li>
<li>Try mistakes: wrap less than 50 SHBC (it is held, not minted), unwrap less than 5 (refused), an address that is wrong.</li></ol></div>
<div class=card><b>Test chain details</b><br><span class=m>wSHBC contract</span> <code>${contract}</code><br>
<span class=m>Test Base RPC</span> <code>http://127.0.0.1:${EVM}</code>, chain ID 31337<br>
<span class=m>Bridge status</span> <a href="http://127.0.0.1:${BRIDGE}/api/b/info" target=_blank>/api/b/info</a> ·
<a href="http://127.0.0.1:${BRIDGE}/api/b/activity" target=_blank>activity</a></div>
<script>
async function go(what){const o=document.getElementById('out');o.textContent='working…';
 const q=new URLSearchParams({shbc:document.getElementById('shbc').value.trim(),eth:document.getElementById('eth').value.trim()});
 const r=await fetch('/test/'+what+'?'+q);o.textContent=await r.text();o.style.color=r.ok?'#3fcf8e':'#ff6b6b';}
</script>`;
http.createServer(async (req, res) => {
  const u = new URL(req.url, 'http://x');
  try {
    if (u.pathname === '/test' || u.pathname === '/test/') { res.setHeader('Content-Type', 'text/html; charset=utf-8'); return res.end(page()); }
    if (u.pathname === '/test/fund') {
      const sa = u.searchParams.get('shbc'), ea = u.searchParams.get('eth'), done = [];
      if (!sa && !ea) throw new Error('Paste an address first');
      if (sa) { await A.rpc('sendtoaddress', sa, 500); done.push('500 SHBC'); }
      if (ea) { if (!isAddress(ea)) throw new Error('That ETH address is not right'); await (await ow.sendTransaction({ to: ea, value: parseEther('0.05') })).wait(); done.push('0.05 ETH'); }
      await A.mine(1);
      return res.end(`Sent ${done.join(' and ')}. The wallet shows it after its next refresh (press Refresh).`);
    }
    if (u.pathname === '/test/mine') { await A.mine(5); return res.end('Mined 5 SHBC blocks.'); }
    let f = path.join(WEB, path.normalize(u.pathname === '/' ? '/index.html' : u.pathname));
    if (!f.startsWith(WEB) || !fs.existsSync(f) || fs.statSync(f).isDirectory()) { res.statusCode = 404; return res.end('not found'); }
    res.setHeader('Content-Type', TYPES[path.extname(f)] || 'application/octet-stream');
    res.setHeader('Cache-Control', 'no-store');
    fs.createReadStream(f).pipe(res);
  } catch (e) { res.statusCode = 400; res.end(e.message.split('\n')[0]); }
}).listen(PORT, '127.0.0.1');
void miner, formatEther;
console.log(`\n  wSHBC local test is running.\n  Open:  http://127.0.0.1:${PORT}/test\n  Stop:  Ctrl+C (everything is deleted)\n`);

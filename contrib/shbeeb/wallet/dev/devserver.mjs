// Development server for the wallet GUI: two private regtest chains (Shbeeb, plus a second one standing in for
// Bitcoin), a "market bot" that posts SHBC/BTC offers and completes swaps, and a static server for web/.
// Open http://127.0.0.1:4610/?network=regtest&shbcApi=http://127.0.0.1:29903&btcApi=http://127.0.0.1:29913
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { startChain, memStore } from '../test/chains.js';
import { accounts, newPhrase, SHBC_NETS, p2wpkhAddress } from '../src/keys.js';
import { UtxoWallet } from '../src/utxo.js';
import { SwapEngine, utxoAdapter } from '../src/swap.js';

const WEB = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../web');
const kids = [];
process.on('exit', () => kids.forEach(k => { try { k.kill(); } catch {} }));       // never leave chains behind
process.on('uncaughtException', e => { console.error(e); process.exit(1); });
process.on('unhandledRejection', e => { console.error(e); process.exit(1); });
const A = await startChain('dev-shbc', 29901, 29902, 29903); kids.push(A.node, A.api);
const B = await startChain('dev-btc', 29911, 29912, 29913); kids.push(B.node, B.api);
const bot = accounts(newPhrase(), 'regtest');
const shbc = new UtxoWallet('shbc', SHBC_NETS.regtest, A.backend, bot.shbc);
const btc = new UtxoWallet('btc', SHBC_NETS.regtest, B.backend, { ...bot.btc, address: p2wpkhAddress(bot.btc.pub, SHBC_NETS.regtest) });
const engine = new SwapEngine({ shbc, chains: { btc: utxoAdapter(btc) }, store: memStore(), log: m => console.log('[bot]', m) });
await A.rpc('sendtoaddress', bot.shbc.address, 500); await B.rpc('sendtoaddress', btc.account.address, 5);
await A.mine(); await B.mine();
while (!(await shbc.balance()) || !(await btc.balance())) await new Promise(r => setTimeout(r, 1000));
await engine.makeOffer({ side: 0, chain: 'btc', shbc: 25_0000_0000n, other: 1_250_000n });      // sell 25 SHBC @ 0.0005
await A.mine(); await new Promise(r => setTimeout(r, 6000));                                   // change must confirm first
await engine.makeOffer({ side: 1, chain: 'btc', shbc: 10_0000_0000n, other: 400_000n });        // buy 10 SHBC @ 0.0004
setInterval(async () => { await A.mine(); await B.mine(); setTimeout(() => engine.tick().catch(e => console.log('[bot]', e.message)), 5500); }, 15_000);

const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.map': 'application/json' };
http.createServer(async (req, res) => {
  const u = new URL(req.url, 'http://x');
  try {
    if (u.pathname === '/dev/fund') {
      const chain = u.searchParams.get('coin') === 'btc' ? B : A;
      const txid = await chain.rpc('sendtoaddress', u.searchParams.get('addr'), Number(u.searchParams.get('amt') || 10));
      await chain.mine();
      return res.end(JSON.stringify({ txid }));
    }
    const f = path.join(WEB, u.pathname === '/' ? 'index.html' : path.normalize(u.pathname));
    if (!f.startsWith(WEB) || !fs.existsSync(f)) { res.writeHead(404); return res.end('not found'); }
    res.writeHead(200, { 'Content-Type': TYPES[path.extname(f)] || 'application/octet-stream' });
    fs.createReadStream(f).pipe(res);
  } catch (e) { res.writeHead(500); res.end(e.message); }
}).listen(4610, '127.0.0.1', () => console.log('wallet dev server on http://127.0.0.1:4610'));
process.on('SIGTERM', async () => { await A.stop(); await B.stop(); process.exit(0); });
process.on('SIGINT', async () => { await A.stop(); await B.stop(); process.exit(0); });

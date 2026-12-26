// End-to-end swaps between two private regtest chains: chain A is Shbeeb, chain B stands in for Bitcoin (same
// script rules: P2WSH, SHA256, CHECKLOCKTIMEVERIFY). Each chain has a node and the coin site's wallet API.
//   node --test test/swap.integration.test.js        (needs build/bin/shbeedb from the repo root build)
import test from 'node:test';
import assert from 'node:assert/strict';
import { accounts, newPhrase, SHBC_NETS, p2wpkhAddress } from '../src/keys.js';
import { UtxoWallet } from '../src/utxo.js';
import { startChain, memStore, sleep } from './chains.js';
import { SwapEngine, utxoAdapter } from '../src/swap.js';

function person(phrase, A, B, clock, log) {
  const acc = accounts(phrase, 'regtest');
  const shbc = new UtxoWallet('shbc', SHBC_NETS.regtest, A.backend, acc.shbc);
  // chain B plays Bitcoin: its own keys (the BTC account), same address format as the regtest node expects
  const btc = new UtxoWallet('btc', SHBC_NETS.regtest, B.backend, { ...acc.btc, address: p2wpkhAddress(acc.btc.pub, SHBC_NETS.regtest) });
  const engine = new SwapEngine({ shbc, chains: { btc: utxoAdapter(btc) }, store: memStore(), now: () => clock.t,
    log: m => log.push(m) });
  return { acc, shbc, btc, engine };
}

test('SHBC <-> BTC atomic swaps, refunds and cancels', { timeout: 600_000 }, async () => {
  const A = await startChain('shbc', 29861, 29862, 29863);
  const B = await startChain('btc', 29871, 29872, 29873);
  const clock = { t: Math.floor(Date.now() / 1000) };
  const logs = [];
  try {
    const maker = person(newPhrase(), A, B, clock, logs);
    const taker = person(newPhrase(), A, B, clock, logs);
    for (const p of [maker, taker]) {
      await A.rpc('sendtoaddress', p.shbc.account.address, 50);
      await B.rpc('sendtoaddress', p.btc.account.address, 5);
    }
    await A.mine(); await B.mine();
    const bal = async () => ({ mS: await maker.shbc.balance(), mB: await maker.btc.balance(), tS: await taker.shbc.balance(), tB: await taker.btc.balance() });
    const both = async () => { await A.mine(30); await B.mine(); await sleep(5200); };   // the API re-reads blocks every 5 s

    // ---- 1. maker sells 10 SHBC for 0.5 BTC (taker pays BTC first)
    let b0 = await bal();
    const o1 = await maker.engine.makeOffer({ side: 0, chain: 'btc', shbc: 10_0000_0000n, other: 5000_0000n });
    await both();
    const book = await A.backend.offers();
    const off = book.find(o => o.txid === o1.id);
    assert.ok(off, 'offer is in the book');
    await taker.engine.take(off);
    await both();
    assert.equal((await maker.engine.tick()).find(s => s.id === o1.id).status, 'filled');
    assert.ok(!(await A.backend.offers()).some(o => o.txid === o1.id), 'a filled offer leaves the book');
    await both();
    assert.equal((await taker.engine.tick()).find(s => s.id === o1.id).status, 'complete');
    await both();
    assert.equal((await maker.engine.tick()).find(s => s.id === o1.id).status, 'complete');
    await both();
    let b1 = await bal();
    const near = (x, y, tol) => assert.ok(x - y <= tol && y - x <= tol, `${x} vs ${y}`);
    near(b1.tS - b0.tS, 10_0000_0000n, 20_000n);   // taker got 10 SHBC (less a claim fee)
    near(b0.tB - b1.tB, 5000_0000n, 20_000n);      // and paid 0.5 BTC (+ fees)
    near(b1.mB - b0.mB, 5000_0000n, 20_000n);      // maker got 0.5 BTC
    near(b0.mS - b1.mS, 10_0000_0000n, 30_000n);   // and paid 10 SHBC
    console.log('swap 1 (maker sells SHBC for BTC): done', logs.splice(0).join(' | '));

    // ---- 2. maker buys 3 SHBC with 0.2 BTC (taker pays SHBC first, inside the take transaction)
    b0 = await bal();
    const o2 = await maker.engine.makeOffer({ side: 1, chain: 'btc', shbc: 3_0000_0000n, other: 2000_0000n });
    await both();
    await taker.engine.take((await A.backend.offers()).find(o => o.txid === o2.id));
    await both();
    assert.equal((await maker.engine.tick()).find(s => s.id === o2.id).status, 'filled');
    await both();
    assert.equal((await taker.engine.tick()).find(s => s.id === o2.id).status, 'complete');
    await both();
    assert.equal((await maker.engine.tick()).find(s => s.id === o2.id).status, 'complete');
    await both();
    b1 = await bal();
    near(b1.mS - b0.mS, 3_0000_0000n, 30_000n);
    near(b1.tB - b0.tB, 2000_0000n, 20_000n);
    console.log('swap 2 (maker buys SHBC with BTC): done', logs.splice(0).join(' | '));

    // ---- 3. the maker goes offline after a take: the taker gets a refund after its timeout
    const o3 = await maker.engine.makeOffer({ side: 0, chain: 'btc', shbc: 1_0000_0000n, other: 1000_0000n });
    await both();
    b0 = await bal();
    const t3 = await taker.engine.take((await A.backend.offers()).find(o => o.txid === o3.id));
    await both();
    assert.ok(b0.tB - (await bal()).tB >= 1000_0000n, 'BTC locked');
    // move both chains' clocks past the taker's timeout
    const later = t3.T1 + 4 * 3600;
    for (const C of [A, B]) { await C.rpc('setmocktime', later); await C.mine(12); }
    clock.t = later;
    await sleep(5200);
    assert.equal((await taker.engine.tick()).find(s => s.id === o3.id).status, 'refunded');
    await both();
    near((await bal()).tB, b0.tB, 20_000n);
    console.log('swap 3 (maker offline): taker refunded', logs.splice(0).join(' | '));

    // ---- 4. cancel an open offer
    const o4 = await maker.engine.makeOffer({ side: 0, chain: 'btc', shbc: 1_0000_0000n, other: 100n, hours: 48 });
    await both();
    assert.ok((await A.backend.offers()).some(o => o.txid === o4.id));
    await maker.engine.cancel(o4.id);
    await both();
    assert.ok(!(await A.backend.offers()).some(o => o.txid === o4.id), 'a cancelled offer leaves the book');
    console.log('offer 4: cancelled');

    // the trade list: the two finished swaps, not the refunded one or the cancelled offer
    await A.mine(); await sleep(5500);
    const trades = await A.backend.trades();
    const ids = trades.map(t => t.offer);
    assert.ok(ids.includes(o1.id) && ids.includes(o2.id), 'finished swaps are trades');
    assert.ok(!ids.includes(o3.id) && !ids.includes(o4.id), 'refunded and cancelled swaps are not');
    assert.ok(trades.every(t => t.chain === 'btc' && t.shbc > 0 && t.other > 0 && t.time > 0));
    const net = await A.backend.network();
    assert.ok(net.hashps > 0 && net.subsidy > 0 && net.spacing === 120);
    console.log('trades:', trades.length, 'network:', JSON.stringify(net));
  } finally {
    await A.stop(); await B.stop();
  }
});

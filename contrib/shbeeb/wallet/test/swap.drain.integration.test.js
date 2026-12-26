// A maker who lists an offer and then sends the coins it promised somewhere else must not be able to take the
// taker's coins: the taker locks first under a secret only it knows, and reveals it only by claiming the maker's lock,
// which never appears. So the maker gets nothing and the taker gets its coins back after its timeout (minus fees).
//   chain A = Shbeeb, chain B stands in for Bitcoin (same script rules), as in swap.integration.test.js
import test from 'node:test';
import assert from 'node:assert/strict';
import { accounts, newPhrase, SHBC_NETS, p2wpkhAddress } from '../src/keys.js';
import { UtxoWallet } from '../src/utxo.js';
import { SwapEngine, utxoAdapter } from '../src/swap.js';
import { OFFER_TICKET } from '../src/swapmsg.js';
import { startChain, memStore, sleep } from './chains.js';

function person(A, B, clock, log) {
  const acc = accounts(newPhrase(), 'regtest');
  const shbc = new UtxoWallet('shbc', SHBC_NETS.regtest, A.backend, acc.shbc);
  const btc = new UtxoWallet('btc', SHBC_NETS.regtest, B.backend, { ...acc.btc, address: p2wpkhAddress(acc.btc.pub, SHBC_NETS.regtest) });
  const engine = new SwapEngine({ shbc, chains: { btc: utxoAdapter(btc) }, store: memStore(), now: () => clock.t, log: m => log.push(m) });
  return { shbc, btc, engine };
}

test('a maker that empties its wallet after listing gets nothing; the taker is refunded', { timeout: 600_000 }, async () => {
  const A = await startChain('drain-shbc', 29931, 29932, 29933);
  const B = await startChain('drain-btc', 29941, 29942, 29943);
  const clock = { t: Math.floor(Date.now() / 1000) };
  const logs = [];
  const near = (x, y, tol, what) => assert.ok(x - y <= tol && y - x <= tol, `${what}: ${x} vs ${y}`);
  try {
    const maker = person(A, B, clock, logs), taker = person(A, B, clock, logs);
    for (const p of [maker, taker]) {
      await A.rpc('sendtoaddress', p.shbc.account.address, 50);
      await B.rpc('sendtoaddress', p.btc.account.address, 5);
    }
    const both = async () => { await A.mine(30); await B.mine(); await sleep(5200); };
    await both();
    const bal = async () => ({ mS: await maker.shbc.balance(), mB: await maker.btc.balance(), tS: await taker.shbc.balance(), tB: await taker.btc.balance() });
    const elsewhereS = await A.rpc('getnewaddress'), elsewhereB = await B.rpc('getnewaddress');
    const pastTimeout = async T1 => {
      const later = T1 + 4 * 3600;
      for (const C of [A, B]) { await C.rpc('setmocktime', later); await C.mine(12); }
      clock.t = later;
      await sleep(5200);
    };

    // ---- 1. maker offers to SELL 10 SHBC for 0.5 BTC, then sends its SHBC away (keeping the offer's ticket)
    const o1 = await maker.engine.makeOffer({ side: 0, chain: 'btc', shbc: 10_0000_0000n, other: 5000_0000n });
    await both();
    const spendable = (await maker.shbc.balance()) - OFFER_TICKET - 100_000n;
    await maker.shbc.send(elsewhereS, spendable);
    await both();
    assert.ok((await maker.shbc.balance()) < 10_0000_0000n, 'maker no longer has the SHBC it offered');
    const off1 = (await A.backend.offers()).find(o => o.txid === o1.id);
    assert.ok(off1, 'the offer is still listed (its ticket was kept)');
    let b0 = await bal();
    const t1 = await taker.engine.take(off1);                      // taker locks 0.5 BTC
    await both();
    assert.ok(b0.tB - (await bal()).tB >= 5000_0000n, 'taker BTC locked');
    for (let i = 0; i < 2; i++) {                                   // the maker tries to answer, but can't lock SHBC
      assert.equal((await maker.engine.tick()).find(s => s.id === o1.id).status, 'open');
      assert.equal((await taker.engine.tick()).find(s => s.id === o1.id).status, 'taken');
      await both();
    }
    assert.ok(logs.some(m => /insufficient|not enough|funds/i.test(m)), 'maker failed for lack of funds: ' + logs.join(' | '));
    await pastTimeout(t1.T1);
    assert.equal((await taker.engine.tick()).find(s => s.id === o1.id).status, 'refunded');
    await both();
    await maker.engine.tick();                                      // nothing the maker does now can reach the taker's coins
    await both();
    let b1 = await bal();
    near(b1.tB, b0.tB, 20_000n, 'taker BTC back (minus fees)');
    near(b1.tS, b0.tS, 20_000n, 'taker SHBC only paid the take message fee');
    assert.equal(b1.mB, b0.mB, 'maker got no BTC');
    console.log('drain 1 (seller emptied SHBC): taker refunded |', logs.splice(0).join(' | '));

    // ---- 2. maker offers to BUY 4 SHBC for 0.25 BTC, then sends its BTC away
    const o2 = await maker.engine.makeOffer({ side: 1, chain: 'btc', shbc: 4_0000_0000n, other: 2500_0000n, hours: 48 });
    await both();
    await maker.btc.send(elsewhereB, (await maker.btc.balance()) - 100_000n);
    await both();
    assert.ok((await maker.btc.balance()) < 2500_0000n, 'maker no longer has the BTC it offered');
    b0 = await bal();
    const t2 = await taker.engine.take((await A.backend.offers()).find(o => o.txid === o2.id));   // taker locks 4 SHBC
    await both();
    assert.ok(b0.tS - (await bal()).tS >= 4_0000_0000n, 'taker SHBC locked');
    for (let i = 0; i < 2; i++) {
      assert.equal((await maker.engine.tick()).find(s => s.id === o2.id).status, 'open');
      assert.equal((await taker.engine.tick()).find(s => s.id === o2.id).status, 'taken');
      await both();
    }
    await pastTimeout(t2.T1);
    assert.equal((await taker.engine.tick()).find(s => s.id === o2.id).status, 'refunded');
    await both();
    await maker.engine.tick();
    await both();
    b1 = await bal();
    near(b1.tS, b0.tS, 30_000n, 'taker SHBC back (minus fees)');
    near(b1.tB, b0.tB, 20_000n, 'taker BTC untouched (fees only)');
    assert.ok(b1.mS <= b0.mS, 'maker got no SHBC');
    console.log('drain 2 (buyer emptied BTC): taker refunded |', logs.splice(0).join(' | '));
  } finally {
    await A.stop(); await B.stop();
  }
});

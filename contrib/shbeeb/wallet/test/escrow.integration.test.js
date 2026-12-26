// Escrow trades end to end on two private regtest chains (A = Shbeeb, B stands in for Bitcoin).
//   node --test test/escrow.integration.test.js        (needs build/bin/shbeebd from the repo root build)
import test from 'node:test';
import assert from 'node:assert/strict';
import { accounts, newPhrase, SHBC_NETS, p2wpkhAddress } from '../src/keys.js';
import { Escrow, memStore } from '../src/escrow.js';
import { startChain, sleep } from './chains.js';

const NET = SHBC_NETS.regtest;
const BTC = 100_000_000;

test('escrow: trade, overpay, cancel, take timeout, late coins, restart, no double pay', { timeout: 900_000 }, async () => {
  const A = await startChain('esc-shbc', 29961, 29962, 29963);
  const B = await startChain('esc-btc', 29971, 29972, 29973);
  const clock = { t: Math.floor(Date.now() / 1000) };
  const logs = [];
  const store = memStore();
  const seed = newPhrase();
  const make = () => new Escrow({ seed, backends: { shbc: A.backend, btc: B.backend }, nets: { shbc: NET, btc: NET },
    store, now: () => clock.t, log: m => logs.push(m),
    opts: { limits: { shbc: 20_000n * 100_000_000n, btc: 100_000_000n, ltc: 100_000_000n } } });
  let esc = make();
  try {
    const who = () => { const a = accounts(newPhrase(), 'regtest'); return { shbc: a.shbc.address, btc: p2wpkhAddress(a.btc.pub, NET) }; };
    const maker = who(), taker = who();
    const sats = async (C, addr) => (await C.backend.utxos(addr)).reduce((s, u) => s + Number(u.amount), 0);
    const settle = async (n = 3) => { for (let i = 0; i < n; i++) { await A.mine(30); await B.mine(1); await sleep(5200); await esc.tick(); } };
    const pays = () => Object.keys(store.state.payouts).length;

    // ---- 1. maker sells 10 SHBC for 0.5 BTC; the taker overpays by 0.01 BTC
    const o = esc.createOrder({ side: 0, coin: 'btc', shbc: 10 * BTC, other: BTC / 2, payout: maker.btc, refund: maker.shbc });
    assert.equal(o.status, 'funding');
    assert.throws(() => esc.take(o.id, { payout: taker.shbc, refund: taker.btc }), /funding/);
    await A.rpc('sendtoaddress', o.deposit.address, 10);
    await settle(1);
    assert.equal(esc.s.orders[o.id].status, 'open');
    assert.equal(esc.openOrders().length, 1);
    const t = esc.take(o.id, { payout: taker.shbc, refund: taker.btc });
    assert.equal(esc.s.orders[o.id].status, 'reserved');
    assert.throws(() => esc.cancel(o.id, o.token), /paying for this order right now/);
    await B.rpc('sendtoaddress', t.deposit.address, 0.51);
    esc = make();                                          // restart mid-trade: state comes back from the store
    await settle(2);
    assert.equal(esc.s.orders[o.id].status, 'done');
    assert.equal(esc.s.takes[t.id].status, 'paid');
    const tS = await sats(A, taker.shbc), mB = await sats(B, maker.btc), tB = await sats(B, taker.btc);
    assert.ok(tS > 10 * BTC - 10_000 && tS <= 10 * BTC, `taker got the SHBC (minus fee): ${tS}`);
    assert.ok(mB > BTC / 2 - 10_000 && mB <= BTC / 2, `maker got the BTC (minus fee): ${mB}`);
    assert.ok(tB > 0.01 * BTC - 10_000 && tB <= 0.01 * BTC, `overpay went back to the taker: ${tB}`);
    const n1 = pays();
    await settle(2);
    assert.equal(pays(), n1, 'no second payout after the trade');

    // ---- 2. cancel: the funded order goes back to the maker
    const o2 = esc.createOrder({ side: 1, coin: 'btc', shbc: 4 * BTC, other: BTC / 4, payout: maker.shbc, refund: maker.btc });
    assert.throws(() => esc.cancel(o2.id, 'wrong'), /wrong token/);
    await B.rpc('sendtoaddress', o2.deposit.address, 0.25);
    await settle(1);
    assert.equal(esc.s.orders[o2.id].status, 'open');
    const before = await sats(B, maker.btc);
    esc.cancel(o2.id, o2.token);
    await settle(2);
    assert.equal(esc.s.orders[o2.id].status, 'refunded');
    const back = (await sats(B, maker.btc)) - before;
    assert.ok(back > BTC / 4 - 10_000 && back <= BTC / 4, `maker's BTC came back: ${back}`);

    // ---- 3. a take that isn't paid in time: order listed again; the taker's late coins are refunded
    const o3 = esc.createOrder({ side: 0, coin: 'btc', shbc: 2 * BTC, other: BTC / 10, payout: maker.btc, refund: maker.shbc });
    await A.rpc('sendtoaddress', o3.deposit.address, 2);
    await settle(1);
    const t3 = esc.take(o3.id, { payout: taker.shbc, refund: taker.btc });
    clock.t += 61 * 60;
    await settle(1);
    assert.equal(esc.s.takes[t3.id].status, 'expired');
    assert.equal(esc.s.orders[o3.id].status, 'open', 'order listed again');
    const tb0 = await sats(B, taker.btc);
    await B.rpc('sendtoaddress', t3.deposit.address, 0.1);
    await settle(2);
    const late = (await sats(B, taker.btc)) - tb0;
    assert.ok(late > BTC / 10 - 10_000 && late <= BTC / 10, `late payment refunded: ${late}`);
    assert.equal(esc.s.orders[o3.id].status, 'open', 'a late payment to an expired take does not fill the order');

    // ---- 4. an order nobody funds is closed; one that expires is refunded
    const o4 = esc.createOrder({ side: 0, coin: 'btc', shbc: BTC, other: BTC / 100, payout: maker.btc, refund: maker.shbc });
    clock.t += 3 * 3600;
    await settle(1);
    assert.equal(esc.s.orders[o4.id].status, 'refunded');
    clock.t += 25 * 3600;                                  // o3 (24 h) has expired by now
    const ms0 = await sats(A, maker.shbc);
    await settle(2);
    assert.equal(esc.s.orders[o3.id].status, 'refunded');
    const back3 = (await sats(A, maker.shbc)) - ms0;
    assert.ok(back3 > 2 * BTC - 10_000 && back3 <= 2 * BTC, `expired order refunded: ${back3}`);

    // ---- 5. limits and bad input
    assert.throws(() => esc.createOrder({ side: 0, coin: 'btc', shbc: 30_000 * BTC, other: BTC, payout: maker.btc, refund: maker.shbc }), /limit/);
    assert.throws(() => esc.createOrder({ side: 0, coin: 'btc', shbc: BTC, other: BTC, payout: 'shbrt1notanaddress', refund: maker.shbc }), /payout is not a valid BTC/);
    assert.throws(() => esc.createOrder({ side: 0, coin: 'doge', shbc: BTC, other: BTC, payout: maker.btc, refund: maker.shbc }), /coins must be/);

    // ---- reserves: nothing held or owed once everything is settled
    const r = await esc.reserves();
    assert.equal(r.shbc.owed, '0'); assert.equal(r.btc.owed, '0');
    const n2 = pays();
    await settle(2);
    assert.equal(pays(), n2, 'nothing is ever paid twice');
    console.log(logs.join('\n'));
  } finally {
    await A.stop(); await B.stop();
  }
});

// GPU rentals end to end on two private regtest chains (A = Shbeeb, B stands in for Bitcoin), with a fake pool meter.
//   node --test test/rentals.integration.test.js        (needs build/bin/shbeebd from the repo root build)
import test from 'node:test';
import assert from 'node:assert/strict';
import { accounts, newPhrase, SHBC_NETS, p2wpkhAddress } from '../src/keys.js';
import { Escrow, memStore } from '../src/escrow.js';
import { Rentals } from '../src/rentals.js';
import { startChain, sleep } from './chains.js';

const NET = SHBC_NETS.regtest;
const COIN = 100_000_000;

/** A pool that answers /api/worker from a list of shares { t, address, worker, guesses }. */
function fakePool() {
  const shares = [];
  const fetch = async url => {
    const q = new URL(url).searchParams, since = Number(q.get('since')), until = Number(q.get('until'));
    const hit = shares.filter(s => s.address === q.get('address') && s.worker.startsWith(q.get('prefix')) && s.t >= since && s.t < until);
    const ts = hit.map(s => s.t);
    return { ok: true, json: async () => ({ guesses: hit.reduce((a, s) => a + s.guesses, 0), shares: hit.length,
      first: ts.length ? Math.min(...ts) : null, last: ts.length ? Math.max(...ts) : null, share_seconds: 10 }) };
  };
  /** `rate` H/s from `from` to `to`, one share every 10 s. */
  const mine = (address, worker, rate, from, to) => { for (let t = from; t < to; t += 10) shares.push({ t, address, worker, guesses: rate * 10 }); };
  return { fetch, mine, shares };
}

test('rentals: pay, mine, bill by delivered work, refund downtime, offline, unpaid, stop, restart', { timeout: 900_000 }, async () => {
  const A = await startChain('rent-shbc', 29981, 29982, 29983);
  const B = await startChain('rent-btc', 29991, 29992, 29993);
  const clock = { t: Math.floor(Date.now() / 1000) };
  const logs = [], store = memStore(), seed = newPhrase(), pool = fakePool();
  const who = () => { const a = accounts(newPhrase(), 'regtest'); return { shbc: a.shbc.address, btc: p2wpkhAddress(a.btc.pub, NET) }; };
  const seller = who(), renter = who(), house = who();
  const make = () => {
    const esc = new Escrow({ seed, backends: { shbc: A.backend, btc: B.backend }, nets: { shbc: NET, btc: NET }, store,
      now: () => clock.t, log: m => logs.push(m), opts: { feeBps: 50, feeTo: { btc: house.btc, shbc: house.shbc }, limits: { btc: BigInt(COIN), shbc: 20_000n * BigInt(COIN) } } });
    return { esc, rent: new Rentals(esc, { pool: 'http://pool.test/coin', fetch: pool.fetch }) };
  };
  let { esc, rent } = make();
  const sats = async (C, addr) => (await C.backend.utxos(addr)).reduce((s, u) => s + Number(u.amount), 0);
  const tick = async () => { await esc.tick(); await rent.tick(); };
  const settle = async (n = 3) => { for (let i = 0; i < n; i++) { await A.mine(30); await B.mine(2); await sleep(5200); await tick(); } };
  try {
    // ---- a seller lists a rig: 0.01 BTC or 2 SHBC per hour; it mines for the seller while idle (1 MH/s measured)
    const { token: rigToken, rig } = rent.registerRig({ name: 'Test rig <b>', addresses: { shbc: seller.shbc, btc: seller.btc },
      prices: { btc: String(COIN / 100), shbc: String(2 * COIN) }, hardware: { gpu: 'RTX 4090', cpu: '16 threads' } });
    assert.equal(rig.name, 'Test rig b', 'names are cleaned');
    const R = rent.rigFor(`Bearer ${rigToken}`);
    assert.throws(() => rent.rigFor('Bearer shbr_0000000000_' + '0'.repeat(48)), /invalid rig token/);
    let job = rent.agent(R, { gpu: 1e6 });
    assert.deepEqual([job.address, job.worker, job.mode], [seller.shbc, `rig${rig.id}`, 'public'], 'idle: mines for the seller');
    assert.equal(rent.listRigs().length, 0, 'not listed before the pool has measured it');
    pool.mine(seller.shbc, `rig${rig.id}g`, 1e6, clock.t - 1800, clock.t);
    await rent.tick();
    assert.ok(Math.abs(R.rate - 1e6) / 1e6 < 0.02, `measured speed ${R.rate}`);
    assert.equal(rent.listRigs().length, 1);

    // ---- 1. rent 2 hours for 0.02 BTC; the rig delivers in full; the seller gets 0.02 BTC minus 0.5% and network fees
    assert.throws(() => rent.createRental({ rig: rig.id, hours: 2, coin: 'ltc', address: renter.shbc, refund: renter.btc }), /does not take/);
    assert.throws(() => rent.createRental({ rig: rig.id, hours: 2, coin: 'btc', address: 'not-an-address', refund: renter.btc }), /SHBC address/);
    const r1 = rent.createRental({ rig: rig.id, hours: 2, coin: 'btc', address: renter.shbc, refund: renter.btc });
    assert.equal(r1.amount, String(COIN / 50));
    assert.throws(() => rent.createRental({ rig: rig.id, hours: 1, coin: 'btc', address: renter.shbc, refund: renter.btc }), /rented right now/);
    assert.equal(rent.listRigs()[0].status, 'reserved');
    await B.rpc('sendtoaddress', r1.deposit.address, 0.02);
    rent.agent(R);
    await settle(1);
    assert.equal(esc.s.rentals[r1.id].status, 'running');
    job = rent.agent(R);
    assert.deepEqual([job.address, job.worker], [renter.shbc, `r${r1.id}`], 'rented: mines for the renter');
    const t0 = esc.s.rentals[r1.id].started;
    pool.mine(renter.shbc, `r${r1.id}g`, 1e6, t0, t0 + 7200);
    pool.mine(seller.shbc, `r${r1.id}g`, 5e6, t0, t0 + 7200);           // work sent elsewhere is never billed
    clock.t = t0 + 7200 + 200; rent.agent(R);
    const sb0 = await sats(B, seller.btc);
    { ({ esc, rent } = make()); }                                    // restart before billing: state comes back
    await settle(3);
    const d1 = esc.s.rentals[r1.id];
    assert.equal(d1.status, 'done');
    assert.equal(d1.billed, String(COIN / 50), 'full delivery: full price');
    const got = (await sats(B, seller.btc)) - sb0;
    assert.ok(got > COIN / 50 * 0.97 - 10_000 && got <= COIN / 50 * 0.97, `seller paid minus the 3% fee: ${got}`);
    assert.equal(await sats(B, house.btc), COIN / 50 * 0.03, 'the 3% rental fee went to the fee address (trades: 0.5%)');
    const n1 = Object.keys(store.state.payouts).length;
    await settle(2);
    assert.equal(Object.keys(store.state.payouts).length, n1, 'no second payout');

    // ---- 2. half the speed for the whole time: the seller gets 0.5/0.9 of the price, the renter the rest back
    const R2 = esc.s.rigs[rig.id];
    rent.agent(R2);
    pool.mine(seller.shbc, `rig${rig.id}g`, 1e6, clock.t - 1800, clock.t);
    R2.rateAt = 0; await rent.tick();
    const r2 = rent.createRental({ rig: rig.id, hours: 1, coin: 'shbc', address: renter.shbc });
    await A.rpc('sendtoaddress', r2.deposit.address, 2);
    rent.agent(R2);
    await settle(1);
    const s2 = esc.s.rentals[r2.id].started;
    pool.mine(renter.shbc, `r${r2.id}c`, 5e5, s2, s2 + 3600);
    const rs0 = await sats(A, renter.shbc);
    clock.t = s2 + 3600 + 200; rent.agent(R2);
    await settle(3);
    const d2 = esc.s.rentals[r2.id];
    assert.equal(d2.status, 'done');
    const want = Math.floor(2 * COIN * Math.floor((0.5 / 0.9) * 1e6) / 1e6);
    assert.ok(Math.abs(Number(d2.billed) - want) <= 2 * COIN * 0.01, `billed ${d2.billed}, about ${want}`);
    const back = (await sats(A, renter.shbc)) - rs0;
    assert.ok(back > 2 * COIN - Number(d2.billed) - 20_000, `unused part refunded: ${back}`);

    // ---- 3. the rig goes offline after 20 minutes: ended after 30 quiet minutes, billed for 20 minutes' work
    const R3 = esc.s.rigs[rig.id];
    rent.agent(R3);
    pool.mine(seller.shbc, `rig${rig.id}g`, 1e6, clock.t - 1800, clock.t);
    R3.rateAt = 0; await rent.tick();
    const r3 = rent.createRental({ rig: rig.id, hours: 4, coin: 'btc', address: renter.shbc, refund: renter.btc });
    await B.rpc('sendtoaddress', r3.deposit.address, 0.04);
    rent.agent(R3);
    await settle(1);
    const s3 = esc.s.rentals[r3.id].started;
    pool.mine(renter.shbc, `r${r3.id}g`, 1e6, s3, s3 + 1200);
    clock.t = s3 + 1200 + 31 * 60; await rent.tick();
    assert.equal(esc.s.rentals[r3.id].status, 'settling');
    assert.equal(esc.s.rentals[r3.id].why, 'the rig went offline');
    clock.t += 200;
    await settle(3);
    const d3 = esc.s.rentals[r3.id];
    assert.equal(d3.status, 'done');
    const exp3 = Number(rent.bill(d3, 1e6 * 1200, d3.endedAt - d3.started));
    assert.equal(Number(d3.billed), exp3);
    assert.ok(exp3 < COIN * 0.04 * 0.1, `only the delivered 20 minutes are billed: ${exp3}`);

    // ---- 4. reserved but never paid: the rig is free again; coins sent late go back
    const R4 = esc.s.rigs[rig.id];
    rent.agent(R4);
    const r4 = rent.createRental({ rig: rig.id, hours: 1, coin: 'btc', address: renter.shbc, refund: renter.btc });
    clock.t += 61 * 60; rent.agent(R4);
    pool.mine(seller.shbc, `rig${rig.id}g`, 1e6, clock.t - 1800, clock.t);   // back to mining for the seller meanwhile
    R4.rateAt = 0;
    await rent.tick();
    assert.equal(esc.s.rentals[r4.id].status, 'expired');
    assert.equal(rent.listRigs()[0]?.status, 'free');
    const rb0 = await sats(B, renter.btc);
    await B.rpc('sendtoaddress', r4.deposit.address, 0.01);
    await settle(3);
    const late = (await sats(B, renter.btc)) - rb0;
    assert.ok(late > COIN / 100 - 10_000 && late <= COIN / 100, `late payment refunded in full, no fee: ${late}`);

    // ---- 5. the renter stops after 30 minutes of a 2-hour rental: billed for 30 minutes
    const R5 = esc.s.rigs[rig.id];
    rent.agent(R5);
    // (still mining for the seller from case 4: the same half hour of idle shares)
    R5.rateAt = 0; await rent.tick();
    const r5 = rent.createRental({ rig: rig.id, hours: 2, coin: 'btc', address: renter.shbc, refund: renter.btc });
    assert.throws(() => rent.stop(r5.id, 'nope'), /wrong token/);
    await B.rpc('sendtoaddress', r5.deposit.address, 0.02);
    rent.agent(R5);
    await settle(1);
    const s5 = esc.s.rentals[r5.id].started;
    pool.mine(renter.shbc, `r${r5.id}g`, 1e6, s5, s5 + 1800);
    clock.t = s5 + 1800; rent.stop(r5.id, r5.token);
    clock.t += 200;
    await settle(3);
    const d5 = esc.s.rentals[r5.id];
    assert.equal(d5.status, 'done');
    assert.equal(d5.billed, String(COIN / 50 / 4), 'a quarter of the time: a quarter of the price');

    // ---- 6. rent only: a measured rig rests while free; the seller ends a rental early and is paid for the work so far
    const R6 = esc.s.rigs[rig.id];
    rent.updateRig(R6, { idle: 'off' });
    rent.agent(R6);
    pool.mine(seller.shbc, `rig${rig.id}g`, 1e6, clock.t - 1800, clock.t);
    R6.rateAt = 0; await rent.tick();
    job = rent.agent(R6);
    assert.equal(job.mining, false, 'rent only: no mining while free');
    assert.equal(job.address, null);
    assert.throws(() => rent.sellerStop(R6), /no rental/);
    clock.t += 3600; rent.agent(R6); R6.rateAt = 0; await rent.tick();
    assert.ok(R6.rate > 0 && rent.listRigs().length === 1, 'still listed with its last speed while resting');
    // a dashboard that quits says goodbye: off the list at once, back on its next check-in
    rent.agent(R6, {}, true);
    assert.equal(rent.listRigs().length, 0, 'hidden as soon as its dashboard quits');
    rent.agent(R6, {});
    assert.equal(rent.listRigs().length, 1, 'listed again when it checks back in');
    const r6 = rent.createRental({ rig: rig.id, hours: 2, coin: 'btc', address: renter.shbc, refund: renter.btc });
    await B.rpc('sendtoaddress', r6.deposit.address, 0.02);
    rent.agent(R6);
    await settle(1);
    assert.equal(esc.s.rentals[r6.id].status, 'running');
    assert.equal(rent.agent(R6).address, renter.shbc, 'rented: mines for the renter even in rent-only mode');
    const s6 = esc.s.rentals[r6.id].started;
    pool.mine(renter.shbc, `r${r6.id}g`, 1e6, s6, s6 + 1800);
    clock.t = s6 + 1800; rent.sellerStop(R6);
    assert.equal(esc.s.rentals[r6.id].why, 'ended by the seller');
    clock.t += 200;
    await settle(3);
    assert.equal(esc.s.rentals[r6.id].status, 'done');
    assert.equal(esc.s.rentals[r6.id].billed, String(COIN / 50 / 4), 'seller paid for the half hour delivered');
    assert.equal(rent.agent(R6).mining, false, 'back to resting after the rental');
    clock.t += 8 * 86400; rent.agent(R6);
    job = rent.agent(R6);
    assert.ok(job.mining && job.measuring && job.address === seller.shbc, 'an old speed: mines for the seller to re-measure');
    assert.ok(logs.every(l => !/stuck|failed on chain/.test(l)), logs.join('\n'));
  } finally {
    await A.stop(); await B.stop();
  }
});
